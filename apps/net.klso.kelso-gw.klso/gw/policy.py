"""Who may open what. Plain objects and pure functions: no database or I/O.

  HostPolicy    one host: its route, and every grant that counts right now
  AuthRequest   everything about one request that the decision needs
  decide()      takes both, answers Allow or Deny

grants.py builds a HostPolicy from the store. visitor.py builds the AuthRequest
from HTTP and turns the answer back into HTTP.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import NamedTuple

from db import Access, NetworkGrant, Scope

import apps
from apps import PathKind


class Network(Enum):
  LAN = "the LAN"
  INTERNET = "the internet"


class Level(Enum):
  API = "App only"  # open and login paths, and requests with a token the app accepts
  PASS = "Normal"  # every path
  USER = "Signed in"  # every path, signed in to the app as `app_account`


@dataclass(frozen=True, slots=True)
class Grant:
  level: Level
  app_account: str | None = None


# ---- The answer ----------------------------------------------------------------


@dataclass(slots=True)
class Allow:
  # What the app gets on top of the request. Cookie replaces the browser's own.
  headers: dict[str, str] = field(default_factory=dict)
  # Still to do before forwarding, by asking the app. Either can turn into a Deny.
  check_token: bool = False
  sign_in_as: str | None = None
  # Someone trying the app's own login. Limited by address, and counted toward a
  # lockdown.
  guess: bool = False


@dataclass(frozen=True, slots=True)
class Deny:
  code: int
  message: str
  # Signing in at the gateway could change the answer.
  sign_in: bool = False
  # What was turned away may have been a guess. Counted toward a lockdown.
  guess: bool = False
  # Seconds until it is worth trying again.
  retry_after: int | None = None


# ---- One host ------------------------------------------------------------------


class GrantKey(NamedTuple):
  """Who is asking, and who a grant is for."""

  network: Network
  # A domain account. None is anyone: someone not signed in, or a grant to all.
  visitor: int | None = None


@dataclass(frozen=True, slots=True)
class HostPolicy:
  app: apps.App
  route: apps.Route
  # On the sign-in domain. Nothing else is served.
  primary: bool = True
  paused: bool = False
  # The internet may reach it, if only to hear that no one can open it.
  offered: bool = False
  # Empty for a network that is closed: paused, or not offered to it.
  grants: dict[GrantKey, Grant] = field(default_factory=dict)
  # The networks where some domain account has a grant.
  sign_in_helps: frozenset[Network] = frozenset()
  # Saved grants that give less than they say.
  warnings: dict[GrantKey, list[str]] = field(default_factory=dict)

  @property
  def host(self) -> str:
    return self.route.host

  def grant_for(self, who: GrantKey) -> Grant | None:
    # A personal grant is never less than anyone's, so it stands alone.
    return self.grants.get(who) or self.grants.get(GrantKey(who.network))

  def open_on(self, network: Network) -> bool:
    return any(key.network is network for key in self.grants)

  def path_kind(self, uri: str) -> PathKind:
    return self.route.sign_in.path_kind(uri)


# ---- One request ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AuthRequest:
  path: PathKind
  who: GrantKey
  # This browser's link to the app is for the identity its grant gives now.
  linked: bool = False
  # Carries an app token of a kind the route knows how to check.
  has_token: bool = False
  # Carries an app credential that Kelso issued to another sign-in.
  foreign_credentials: bool = False
  # A browser loading a page, not a script or an app client.
  web_navigating: bool = False
  # What the app may see, without the gateway's own.
  cookies: str = ""


OPERATOR = "Whoever runs this gateway can change that."


def decide(policy: HostPolicy, r: AuthRequest) -> Allow | Deny:
  grant = policy.grant_for(r.who)
  if not grant:
    return unauthorized(policy, r)
  if r.foreign_credentials:
    # Signing in replaces them. Linked already, that has been tried.
    return Deny(
      401,
      "This browser holds an app sign-in that is not its own.",
      sign_in=not r.linked and r.who.network in policy.sign_in_helps,
    )

  sign_in = policy.route.sign_in
  browser, app_client = {"Cookie": r.cookies}, {"Cookie": ""}
  guess = r.path is PathKind.LOGIN and r.who.visitor is None
  # fmt: off
  match grant.level, r.path, r.has_token:
    #    level       path                            token
    case Level.USER, _,                              False if sign_in.sends_headers:
      return Allow(browser, sign_in_as=grant.app_account)
    case Level.USER, _,                              False if not r.linked:
      return Deny(401, f"Sign in to {policy.app.name} again.", sign_in=True)
    case Level.USER | Level.PASS, _,                 _:
      return Allow(browser, guess=guess)
    case Level.API,  PathKind.OPEN | PathKind.LOGIN, _:
      return Allow(app_client, guess=guess)
    case Level.API,  PathKind.SIGN_IN,               True:
      return Allow(app_client, check_token=True)
    case _:
      return unauthorized(policy, r)
  # fmt: on


def unauthorized(policy: HostPolicy, r: AuthRequest) -> Deny:
  """No grant covers this. Says what would, if anything."""
  name, network = policy.app.name, r.who.network
  if not policy.open_on(network):
    where = f"{policy.host} from {network.value}"
    return Deny(403, f"No one can open {where} right now. {OPERATOR}")
  if r.who.visitor is not None:
    return Deny(403, f"Your account cannot open {policy.host}.")
  if network in policy.sign_in_helps:
    return Deny(401, f"Sign in to open {policy.host}.", sign_in=not r.has_token)
  # Open to the app's own clients only.
  if not r.web_navigating:
    return Deny(401, f"{name} needs a token here.")
  return Deny(403, f"No one can sign in to {name} yet. {OPERATOR}")


# ---- Building a HostPolicy from what is saved ----------------------------------


class AccountGrant(NamedTuple):
  account: int
  app_account: str | None = None
  scope: Scope = Scope.ANY


SCOPES = {
  Scope.ANY: ("Any", tuple(Network)),
  Scope.LAN: ("Local", (Network.LAN,)),
  Scope.INTERNET: ("Internet", (Network.INTERNET,)),
}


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


def host_policy(
  app: apps.App,
  route: apps.Route,
  access: Access,
  account_grants: Iterable[AccountGrant] = (),
  *,
  internet_off: bool = False,
) -> HostPolicy:
  """`account_grants` are those of active accounts on this app and host."""
  grants: dict[GrantKey, Grant] = {}
  warnings: dict[GrantKey, list[str]] = {}

  for network, own in (
    (Network.LAN, access.lan_grant),
    (Network.INTERNET, access.internet_grant),
  ):
    key, saved = GrantKey(network), (own, access.any_grant)
    if NetworkGrant.PASS in saved:
      grants[key] = Grant(Level.PASS)
    elif NetworkGrant.API in saved and supports_api(route.sign_in):
      grants[key] = Grant(Level.API)
    if NetworkGrant.API in saved and not supports_api(route.sign_in):
      warnings[key] = ["This route no longer declares an API."]

  # A grant for any network is one for each. Those go first, so that one saved
  # for a single network replaces it there.
  for g in sorted(account_grants, key=lambda g: g.scope != Scope.ANY):
    label, networks = SCOPES[g.scope]
    named = g.app_account is not None
    problem = account_problem(route.sign_in, g.app_account) if named else ""
    for network in networks:
      key = GrantKey(network, g.account)
      if problem:
        # Never sign someone in as a different user to make up for a lost one.
        grants[key] = Grant(Level.PASS)
        note = f"{label} · {g.app_account} — {problem}"
        warnings.setdefault(key, []).append(note)
      elif named:
        grants[key] = Grant(Level.USER, g.app_account)
      else:
        grants.setdefault(key, Grant(Level.PASS))

  offered = access.internet and not internet_off
  open_on = {
    Network.LAN: not access.paused,
    Network.INTERNET: not access.paused and offered,
  }
  counting = {key: grant for key, grant in grants.items() if open_on[key.network]}
  sign_in_helps = frozenset(k.network for k in counting if k.visitor is not None)
  return HostPolicy(
    app,
    route,
    paused=access.paused,
    offered=offered,
    grants=counting,
    sign_in_helps=sign_in_helps,
    warnings=warnings,
  )
