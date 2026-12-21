"""Hostname access, decided in two separate steps. No database or request I/O.

build(facts) runs once per change and settles everything that cascades: switches,
lost capabilities, inactive accounts and aliases. One request then asks twice:

  access(table, host, network)      is this host open on this network at all?
  authorize(table, host, visitor)   may this visitor in: pass, sign in, or deny?

Neither builds a response.
"""

from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import NamedTuple

from db import Access, NetworkGrant, Scope

import apps


class Level(Enum):
  NONE = 0
  API = 1  # open and login paths, plus requests carrying a token the app accepts
  PASS = 2  # pass through
  USER = 3  # pass through with automatic sign-in


class Network(Enum):
  LAN = "LAN"
  INTERNET = "the internet"


# None in a compiled key means Anyone, including signed-in accounts.
Key = tuple[str, Network, int | None]


class Closed(StrEnum):
  """Why a host is shut on a network, whoever asks."""

  NO_GRANTS = "no grants on this network"
  UNKNOWN_HOST = "unknown host"
  MISSING_OWNER = "missing route or owner"
  SECONDARY = "secondary domain requires an alias"
  INACTIVE_ALIAS = "inactive alias"
  PRIVATE_TARGET = "alias needs public pass through"
  PAUSED = "paused"
  INTERNET_OFF = "internet off"
  ROUTE_OFF = "route internet off"
  LOCKDOWN = "lockdown"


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
  scope: Scope = Scope.ANY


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
  # Step two.
  grants: dict[Key, Grant]
  # Step one. Lockdown runs on a clock, so access takes it live.
  closed: dict[tuple[str, Network], Closed]
  accounts: frozenset[int]
  # Hosts where some domain account has a grant.
  sign_in_helps: frozenset[tuple[str, Network]]
  # A saved grant that gives less than it says, by the grant's own key.
  warnings: dict[Key, str]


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


def _personal(f: Facts, routes, warnings):
  # Expand Any first. On equal access a network-specific identity wins.
  grants = {}
  for g in sorted(f.account_grants, key=lambda g: g.scope != Scope.ANY):
    host = routes.get(g.host)
    if not host or host.app != g.app or not host.primary or g.account not in f.accounts:
      continue
    problem = (
      account_problem(host.sign_in, g.app_account) if g.app_account is not None else ""
    )
    for network in Network:
      if g.scope not in (Scope.ANY, Scope[network.name]):
        continue
      key = g.host, network, g.account
      if problem:
        warnings[key] = problem
      if g.app_account and not problem:
        grants[key] = Grant(Level.USER, g.app_account, "personal")
      else:
        grants.setdefault(key, Grant(Level.PASS, via="personal"))
  return grants


def _anyone(host, network, warnings, name):
  specific = (
    host.access.lan_grant if network is Network.LAN else host.access.internet_grant
  )
  saved = (specific, host.access.any_grant)
  if NetworkGrant.API in saved and not supports_api(host.sign_in):
    warnings[name, network, None] = "This route no longer declares an API."
  via = f"Everyone on {network.value}"
  if NetworkGrant.PASS in saved:
    return Grant(Level.PASS, via=via)
  if NetworkGrant.API in saved and supports_api(host.sign_in):
    return Grant(Level.API, via=via)


def build(f: Facts) -> Table:
  hosts = {}
  closed = {}
  warnings = {}
  routes = {name: host for name, host in f.hosts.items() if name not in f.aliases}
  grants = _personal(f, routes, warnings)
  sign_in_helps = frozenset((name, network) for name, network, _ in grants)

  for name, host in routes.items():
    hosts[name] = Served(host.app, name)
    for network in Network:
      key = name, network
      if not host.primary:
        closed[key] = Closed.SECONDARY
        continue
      public = _anyone(host, network, warnings, name)
      if public:
        grants[name, network, None] = public
      if network is Network.INTERNET and f.internet_off:
        closed[key] = Closed.INTERNET_OFF
      elif network is Network.INTERNET and not host.access.internet:
        closed[key] = Closed.ROUTE_OFF
      elif host.access.paused:
        closed[key] = Closed.PAUSED
      elif not public and key not in sign_in_helps:
        closed[key] = Closed.NO_GRANTS

  for name, alias in f.aliases.items():
    hosts[name] = Served(alias.app, alias.target)
    target = routes.get(alias.target)
    public = grants.get((alias.target, Network.INTERNET, None))
    why = None
    if not alias.usable:
      why = Closed.INACTIVE_ALIAS
    elif not target or target.app != alias.app:
      why = Closed.MISSING_OWNER
    elif not target.primary:
      why = Closed.SECONDARY
    elif not public or public.level != Level.PASS:
      why = Closed.PRIVATE_TARGET
    for network in Network:
      # The alias has its own Anyone grant, even on a LAN with no primary grant.
      reason = why or closed.get((alias.target, network))
      if reason and reason != Closed.NO_GRANTS:
        closed[name, network] = reason
      if not why:
        grants[name, network, None] = Grant(Level.PASS, via=f"alias of {alias.target}")

  return Table(hosts, grants, closed, frozenset(f.accounts), sign_in_helps, warnings)


def access(
  table: Table, host: str, network: Network, locked_down: bool = False
) -> Closed | None:
  """None when open. Nothing about the visitor."""
  if host not in table.hosts:
    return Closed.UNKNOWN_HOST
  if why := table.closed.get((host, network)):
    return why
  if locked_down and network is Network.INTERNET:
    return Closed.LOCKDOWN
  return None


# ---- Step two: may this visitor in? ------------------------------------------


@dataclass(frozen=True, slots=True)
class Visitor:
  network: Network
  # Signed in at the gateway as this active domain account.
  account: int | None = None
  # Carries an app token the route knows how to check.
  token: bool = False


@dataclass(frozen=True, slots=True)
class Pass:
  # Sign the visitor in to the app as this.
  app_account: str | None = None
  # False for app API access: none of the browser's cookies go along.
  browser: bool = True


@dataclass(frozen=True, slots=True)
class PassIfTokenValid:
  """Pass if the app accepts the token carried. Only the app can say."""


@dataclass(frozen=True, slots=True)
class SignIn:
  """Denied, but signing in at the gateway could change that."""


@dataclass(frozen=True, slots=True)
class Deny:
  pass


Authorization = Pass | PassIfTokenValid | SignIn | Deny


def held(table: Table, host: str, visitor: Visitor) -> Grant:
  """Personal grants always include Normal. Anyone covers all other visitors."""
  network = visitor.network
  personal = table.grants.get((host, network, visitor.account))
  return personal or table.grants.get((host, network, None), Grant())


def authorize(
  table: Table, host: str, visitor: Visitor, open_path: bool = False
) -> Authorization:
  """For an available host. Only App access depends on the path or token check."""
  grant = held(table, host, visitor)
  if grant.level is Level.USER and not visitor.token:
    return Pass(grant.app_account)
  if grant.level in (Level.USER, Level.PASS):
    return Pass()
  if grant.level is Level.API:
    if open_path:
      return Pass(browser=False)
    if visitor.token:
      return PassIfTokenValid()
  if visitor.account is None and (host, visitor.network) in table.sign_in_helps:
    return SignIn()
  return Deny()
