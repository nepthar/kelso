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


@dataclass(frozen=True, slots=True)
class HostPolicy:
  app: str
  target: str
  # Switches and route validity, independent of the grants on this network.
  unavailable: Closed | None = None
  is_alias: bool = False
  anyone: Grant = Grant()
  accounts: dict[int, Grant] = field(default_factory=dict)
  warnings: dict[int, list[str]] = field(default_factory=dict)
  network_warning: str = ""

  @property
  def blocked(self):
    return self.unavailable not in (None, Closed.PAUSED)

  @property
  def sign_in_helps(self):
    return bool(self.accounts)

  @property
  def has_grants(self):
    return self.sign_in_helps or self.anyone.level != Level.NONE

  @property
  def closed(self):
    return self.unavailable or (None if self.has_grants else Closed.NO_GRANTS)

  def grant_for(self, account):
    # Personal access always includes Normal, the most Anyone can receive.
    return self.accounts.get(account, self.anyone)


@dataclass(frozen=True, slots=True)
class Table:
  hosts: dict[tuple[str, Network], HostPolicy]
  accounts: frozenset[int]

  def host(self, name, network):
    return self.hosts.get((name, network), UNKNOWN)


UNKNOWN = HostPolicy("", "", Closed.UNKNOWN_HOST)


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


def _availability(host, network, internet_off):
  if not host.primary:
    return Closed.SECONDARY
  if network is Network.INTERNET:
    if internet_off:
      return Closed.INTERNET_OFF
    if not host.access.internet:
      return Closed.ROUTE_OFF
  return Closed.PAUSED if host.access.paused else None


def _primary(name, host, network, internet_off):
  why = _availability(host, network, internet_off)
  if not host.primary:
    return HostPolicy(host.app, name, why)
  specific = (
    host.access.lan_grant if network is Network.LAN else host.access.internet_grant
  )
  saved = (specific, host.access.any_grant)
  api = NetworkGrant.API in saved
  warning = ""
  if api and not supports_api(host.sign_in):
    warning = "This route no longer declares an API."
  anyone = Grant()
  if NetworkGrant.PASS in saved:
    anyone = Grant(Level.PASS, via=f"Everyone on {network.value}")
  elif api and not warning:
    anyone = Grant(Level.API, via=f"Everyone on {network.value}")
  return HostPolicy(host.app, name, why, anyone=anyone, network_warning=warning)


def _personal(hp, grant, problem):
  # Any is applied first. An explicit identity replaces it even when broken:
  # never sign someone in as a different user to compensate for a missing one.
  account, name = grant.account, grant.app_account
  normal = Grant(Level.PASS, via="personal")
  if problem:
    scope = {Scope.ANY: "Any", Scope.LAN: "Local", Scope.INTERNET: "Internet"}[
      grant.scope
    ]
    hp.warnings.setdefault(account, []).append(f"{scope} · {name} — {problem}")
    hp.accounts[account] = normal
  elif name:
    hp.accounts[account] = Grant(Level.USER, name, "personal")
  else:
    hp.accounts.setdefault(account, normal)


def _alias_problem(alias, target):
  if not alias.usable:
    return Closed.INACTIVE_ALIAS
  if target is None or target.is_alias or target.app != alias.app:
    return Closed.MISSING_OWNER
  if target.unavailable == Closed.SECONDARY:
    return Closed.SECONDARY
  if target.anyone.level != Level.PASS:
    return Closed.PRIVATE_TARGET


def build(f: Facts) -> Table:
  hosts = {
    (name, n): _primary(name, host, n, f.internet_off)
    for name, host in f.hosts.items()
    if name not in f.aliases
    for n in Network
  }
  for g in sorted(f.account_grants, key=lambda g: g.scope != Scope.ANY):
    host = f.hosts.get(g.host)
    if (
      not host
      or not host.primary
      or g.host in f.aliases
      or host.app != g.app
      or g.account not in f.accounts
    ):
      continue
    problem = (
      account_problem(host.sign_in, g.app_account) if g.app_account is not None else ""
    )
    for n in Network:
      if g.scope in (Scope.ANY, Scope[n.name]):
        _personal(hosts[g.host, n], g, problem)

  for name, alias in f.aliases.items():
    why = _alias_problem(alias, hosts.get((alias.target, Network.INTERNET)))
    anyone = Grant() if why else Grant(Level.PASS, via=f"alias of {alias.target}")
    for n in Network:
      # Inherit the target's switches, never its LAN grants or personal identity.
      unavailable = why or hosts[alias.target, n].unavailable
      hosts[name, n] = HostPolicy(
        alias.app, alias.target, unavailable, is_alias=True, anyone=anyone
      )
  return Table(hosts, frozenset(f.accounts))


def access(
  table: Table, host: str, network: Network, locked_down=False
) -> Closed | None:
  why = table.host(host, network).closed
  if not why and locked_down and network is Network.INTERNET:
    return Closed.LOCKDOWN
  return why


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
  forward_cookies: bool = True
  throttle_login: bool = False


@dataclass(frozen=True, slots=True)
class PassIfTokenValid:
  """Pass if the app accepts the token carried. Only the app can say."""


@dataclass(frozen=True, slots=True)
class SignIn:
  """Denied, but signing in at the gateway could change that."""


@dataclass(frozen=True, slots=True)
class Deny:
  signed_in: bool = False


Authorization = Pass | PassIfTokenValid | SignIn | Deny


def authorize(
  table: Table, host: str, visitor: Visitor, kind=apps.PathKind.SIGN_IN
) -> Authorization:
  """Step two assumes the host is available. Inactive accounts are signed out."""
  hp = table.host(host, visitor.network)
  account = visitor.account if visitor.account in table.accounts else None
  grant = hp.grant_for(account)
  throttle = account is None and kind is apps.PathKind.LOGIN
  if grant.level in (Level.USER, Level.PASS):
    return Pass(None if visitor.token else grant.app_account, throttle_login=throttle)
  if grant.level is Level.API:
    if kind in (apps.PathKind.OPEN, apps.PathKind.LOGIN):
      return Pass(forward_cookies=False, throttle_login=throttle)
    if visitor.token:
      return PassIfTokenValid()
  if account is None and not visitor.token and hp.sign_in_helps:
    return SignIn()
  return Deny(signed_in=account is not None)
