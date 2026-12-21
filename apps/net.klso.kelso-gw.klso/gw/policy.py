"""Hostname access, decided in two separate steps. No database or request I/O.

build(facts) runs once per change and settles everything that cascades: switches,
lost capabilities, inactive accounts and aliases. One request then asks twice:

  access(table, host, network)      is this host open on this network at all?
  authorize(table, host, visitor)   may this visitor in: pass, sign in, or deny?

Neither builds a response.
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


class Closed(StrEnum):
  """Why a host is shut on a network, whoever asks."""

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
  grants: dict[tuple[str, Principal], Grant]
  # Step one. Lockdown runs on a clock, so access takes it live.
  closed: dict[tuple[str, Network], Closed]
  accounts: frozenset[int]
  # Hosts where some domain account has a grant.
  sign_in_helps: frozenset[str]
  # A saved grant that gives less than it says, by the grant's own key.
  warnings: dict[tuple[str, Principal], str]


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
  closed: dict[tuple[str, Network], Closed] = {}
  warnings: dict[tuple[str, Principal], str] = {}
  # An alias takes its name from any route stored under it.
  routes = {name: host for name, host in f.hosts.items() if name not in f.aliases}

  for name, host in routes.items():
    hosts[name] = Served(host.app, name)
    if not host.primary:
      closed[name, Network.LAN] = closed[name, Network.INTERNET] = Closed.SECONDARY
      continue
    if host.access.paused:
      closed[name, Network.LAN] = closed[name, Network.INTERNET] = Closed.PAUSED
    if f.internet_off:
      closed[name, Network.INTERNET] = Closed.INTERNET_OFF
    elif not host.access.internet:
      closed[name, Network.INTERNET] = Closed.ROUTE_OFF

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
      why = Closed.INACTIVE_ALIAS
    elif not target or target.app != alias.app:
      why = Closed.MISSING_OWNER
    elif not target.primary:
      why = Closed.SECONDARY
    elif not public:
      why = Closed.PRIVATE_TARGET
    for network in Network:
      if reason := why or closed.get((alias.target, network)):
        closed[name, network] = reason
      if not why:
        grants[name, network] = Grant(Level.PASS, via=f"alias of {alias.target}")

  return Table(hosts, grants, closed, frozenset(f.accounts), sign_in_helps, warnings)


# ---- Step one: is the host open on this network? ------------------------------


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
  """The most a visitor holds on a host: their own grant or their network's."""
  # Most specific first: max() keeps the first of equals, so a visitor's own
  # grant, and its app account, wins a tie with the network's.
  principals = (visitor.account, visitor.network)
  found = (table.grants.get((host, p), Grant()) for p in principals)
  return max(found, key=lambda g: g.level)


def authorize(
  table: Table, host: str, visitor: Visitor, open_path: bool = False
) -> Authorization:
  """For a host that is open. open_path: an open or login path the route declares."""
  grant = held(table, host, visitor)
  # fmt: off
  match grant.level, open_path, visitor.token:
    #    level       open path  token
    case Level.PASS, _,         False:
      return Pass(grant.app_account)
    case Level.PASS, _,         True:
      return Pass()  # its own token: never a browser identity
    case Level.API,  True,      _:
      return Pass(browser=False)
    case Level.API,  False,     True:
      return PassIfTokenValid()
  # fmt: on
  # Sign-in helps only someone signed out, where some account has a grant.
  if visitor.account is None and host in table.sign_in_helps:
    return SignIn()
  return Deny()
