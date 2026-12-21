"""Hostname access as (host, principal) -> grant. No database or request I/O.

build(facts) runs once per change and settles everything that cascades: switches,
lost capabilities, inactive accounts and aliases. One request is then
admit(table, request), which answers with one of three results and never builds
a response. The caller forwards a pass and hands every denial to one refuse().
"""

from dataclasses import dataclass, field
from enum import Enum, IntEnum, StrEnum
from typing import NamedTuple

from db import Access, NetworkGrant

import apps


class Level(IntEnum):
  NONE = 0
  API = 1  # open and login paths, plus requests carrying a token the app accepts
  PASS = 2  # pass through


class Network(Enum):
  LAN = "LAN"
  INTERNET = "the internet"


# What a grant names: a network, or a domain account by id. A request holds its
# network and, signed in, its account.
Principal = Network | int


class DenyReason(StrEnum):
  # The host is closed on this network, whoever asks.
  UNKNOWN_HOST = "unknown host"
  MISSING_OWNER = "missing route or owner"
  SECONDARY = "secondary domain requires an alias"
  INACTIVE_ALIAS = "inactive alias"
  PRIVATE_TARGET = "alias needs public pass through"
  PAUSED = "paused"
  INTERNET_OFF = "internet off"
  ROUTE_OFF = "route internet off"
  LOCKDOWN = "lockdown"
  # This visitor has too little here for this request.
  NO_GRANT = "no grant"
  BAD_TOKEN = "bad token"
  # Found only while checking a token or forwarding.
  TOO_MANY = "too many attempts"
  APP_BUSY = "app busy"
  APP_UNREACHABLE = "app unreachable"
  SIGN_IN_FAILED = "app sign-in failed"
  FOREIGN_CREDENTIALS = "another browser's credentials"
  CHANGED = "access changed"


@dataclass(frozen=True, slots=True)
class Grant:
  level: Level = Level.NONE
  # Only ever on an account's own grant.
  app_account: str | None = None
  # For the admin pages.
  via: str = ""


# ---- What the table is built from -------------------------------------------


@dataclass(frozen=True, slots=True)
class HostFacts:
  app: str
  sign_in: apps.SignIn
  # On the sign-in domain.
  primary: bool
  access: Access


class AccountGrant(NamedTuple):
  app: str
  host: str
  account: int
  app_account: str | None


class AliasFacts(NamedTuple):
  app: str
  target: str
  # An unused name on a secondary domain.
  usable: bool


@dataclass(slots=True)
class Facts:
  hosts: dict[str, HostFacts]
  # Active domain accounts.
  accounts: set[int] = field(default_factory=set)
  account_grants: list[AccountGrant] = field(default_factory=list)
  aliases: dict[str, AliasFacts] = field(default_factory=dict)
  internet_off: bool = False


# ---- The table ---------------------------------------------------------------


class Served(NamedTuple):
  app: str
  # The route that answers: an alias names its target's.
  target: str


@dataclass(frozen=True, slots=True)
class Table:
  # Every name served, aliases included.
  hosts: dict[str, Served]
  grants: dict[tuple[str, Principal], Grant]
  # Visitor-independent. Lockdown runs on a clock, so admit takes it live.
  closed: dict[tuple[str, Network], DenyReason]
  accounts: frozenset[int]
  # Hosts where some domain account has a grant.
  sign_in_helps: frozenset[str]
  # A saved grant that gives less than it says, by the grant's own key.
  warnings: dict[tuple[str, Principal], str]

  def access(self, host: str, network: Network, account: int | None) -> Grant:
    # Most specific first: max() keeps the first of equals, so a visitor's own
    # grant, and its app account, wins a tie with the network's.
    held = (account, network)
    found = (self.grants.get((host, p), Grant()) for p in held)
    return max(found, key=lambda g: g.level)


def supports_api(sign_in):
  return bool(sign_in.open_paths or sign_in.login_paths or sign_in.check)


def account_problem(sign_in, name):
  if not name.strip() or not name.isprintable():
    return "Enter a printable app account name."
  if not sign_in.signs_in_as_account:
    return "This route does not support automatic sign-in."
  if not sign_in.takes(name):
    return "This route no longer lists that app account."
  if sign_in.sends_headers and not apps.fits_header(name):
    return "This route needs an app account name that fits in a Latin-1 header."
  return ""


def build(f: Facts) -> Table:
  hosts: dict[str, Served] = {}
  grants: dict[tuple[str, Principal], Grant] = {}
  closed: dict[tuple[str, Network], DenyReason] = {}
  warnings: dict[tuple[str, Principal], str] = {}
  # An alias takes its name from any route stored under it.
  routes = {name: host for name, host in f.hosts.items() if name not in f.aliases}

  for name, host in routes.items():
    hosts[name] = Served(host.app, name)
    if not host.primary:
      closed[name, Network.LAN] = closed[name, Network.INTERNET] = DenyReason.SECONDARY
      continue
    if host.access.paused:
      closed[name, Network.LAN] = closed[name, Network.INTERNET] = DenyReason.PAUSED
    if f.internet_off:
      closed[name, Network.INTERNET] = DenyReason.INTERNET_OFF
    elif not host.access.internet:
      closed[name, Network.INTERNET] = DenyReason.ROUTE_OFF

    saved = {
      Network.LAN: host.access.lan_grant,
      Network.INTERNET: host.access.internet_grant,
    }
    for network, grant in saved.items():
      if grant == NetworkGrant.API and not supports_api(host.sign_in):
        warnings[name, network] = "This route no longer declares an API."
      elif grant is not None:
        level = Level.PASS if grant == NetworkGrant.PASS else Level.API
        grants[name, network] = Grant(level, via=f"Everyone on {network.value}")

  for g in f.account_grants:
    host = routes.get(g.host)
    # Saved for a route that is gone, or now another app's: inactive.
    if not host or host.app != g.app or not host.primary:
      continue
    if g.account not in f.accounts:
      continue
    app_account = g.app_account
    if app_account is not None and (
      problem := account_problem(host.sign_in, app_account)
    ):
      # Pass through stays. Only the identity is lost.
      warnings[g.host, g.account] = problem
      app_account = None
    grants[g.host, g.account] = Grant(Level.PASS, app_account, via="personal")

  sign_in_helps = frozenset(name for name, p in grants if isinstance(p, int))

  # An alias is its target's public site on both networks, or nothing. It never
  # carries an account's grant.
  for name, alias in f.aliases.items():
    hosts[name] = Served(alias.app, alias.target)
    target = routes.get(alias.target)
    public = grants.get((alias.target, Network.INTERNET), Grant()).level is Level.PASS
    why = None
    if not alias.usable:
      why = DenyReason.INACTIVE_ALIAS
    elif not target or target.app != alias.app:
      why = DenyReason.MISSING_OWNER
    elif not target.primary:
      why = DenyReason.SECONDARY
    elif not public:
      why = DenyReason.PRIVATE_TARGET
    for network in Network:
      if reason := why or closed.get((alias.target, network)):
        closed[name, network] = reason
      if not why:
        grants[name, network] = Grant(Level.PASS, via=f"alias of {alias.target}")

  return Table(hosts, grants, closed, frozenset(f.accounts), sign_in_helps, warnings)


# ---- One request -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Request:
  host: str
  network: Network
  account: int | None = None
  # An open or login path the route declares.
  open_path: bool = False
  # Carries an app token the route knows how to check.
  token: bool = False
  # A browser loading a page. Only refusals read it.
  web_navigating: bool = False
  locked_down: bool = False


@dataclass(frozen=True, slots=True)
class PassAdmissionResult:
  # Sign the visitor in to the app as this.
  app_account: str | None = None
  # False for app API access: none of the browser's cookies go along.
  browser: bool = True


@dataclass(frozen=True, slots=True)
class TokenAdmissionResult:
  """Pass if the app accepts the token carried. Only the app can say."""


@dataclass(frozen=True, slots=True)
class DenyAdmissionResult:
  reason: DenyReason
  # Signing in at the gateway could change the answer.
  auth_redirect: bool = False
  retry_after: int = 0


AdmissionResult = PassAdmissionResult | TokenAdmissionResult | DenyAdmissionResult


def closed(table: Table, r: Request) -> DenyAdmissionResult | None:
  """Whether the host is shut on this network. Nothing about the visitor."""
  if r.host not in table.hosts:
    return DenyAdmissionResult(DenyReason.UNKNOWN_HOST)
  if reason := table.closed.get((r.host, r.network)):
    return DenyAdmissionResult(reason)
  if r.locked_down and r.network is Network.INTERNET:
    return DenyAdmissionResult(DenyReason.LOCKDOWN)
  return None


def admit(table: Table, r: Request) -> AdmissionResult:
  """Policy only. Never builds a response."""
  Pass, Deny = PassAdmissionResult, DenyAdmissionResult
  if denied := closed(table, r):
    return denied

  # What this visitor has here, against what this request is.
  grant = table.access(r.host, r.network, r.account)
  # fmt: off
  match grant.level, r.open_path, r.token:
    #    level       open path  token
    case Level.PASS, _,         False:
      return Pass(grant.app_account)
    case Level.PASS, _,         True:
      return Pass()  # its own token: never a browser identity
    case Level.API,  True,      _:
      return Pass(browser=False)
    case Level.API,  False,     True:
      return TokenAdmissionResult()
    case _:
      return Deny(DenyReason.NO_GRANT, auth_redirect=r.host in table.sign_in_helps)
  # fmt: on
