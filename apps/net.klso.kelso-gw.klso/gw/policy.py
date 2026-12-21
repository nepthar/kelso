"""Resolve hostname access from in-memory facts. No database or request I/O."""

from dataclasses import dataclass, field
from enum import StrEnum

from db import NetworkGrant

import apps


class Block(StrEnum):
  MISSING_OWNER = "missing route or owner"
  SECONDARY = "secondary domain requires an alias"
  INACTIVE_ALIAS = "inactive alias"
  PRIVATE_TARGET = "alias needs public pass through"
  PAUSED = "paused"
  INTERNET_OFF = "internet off"
  ROUTE_OFF = "route internet off"
  LOCKDOWN = "lockdown"


@dataclass(frozen=True, slots=True)
class HostStatus:
  """Why each network is blocked, independent of the visitor."""

  lan: Block | None = None
  internet: Block | None = None
  sign_in: apps.SignIn | None = apps.SignIn()

  @classmethod
  def unavailable(cls, reason: Block):
    return cls(lan=reason, internet=reason, sign_in=None)


def route_status(sign_in, access, *, internet_off, locked_down) -> HostStatus:
  if access.paused:
    return HostStatus(Block.PAUSED, Block.PAUSED, sign_in)
  if internet_off:
    return HostStatus(internet=Block.INTERNET_OFF, sign_in=sign_in)
  if not access.internet:
    return HostStatus(internet=Block.ROUTE_OFF, sign_in=sign_in)
  if locked_down:
    return HostStatus(internet=Block.LOCKDOWN, sign_in=sign_in)
  return HostStatus(sign_in=sign_in)


@dataclass(slots=True)
class Grants:
  """All sources on one hostname, with group membership already expanded."""

  lan: NetworkGrant | None = None
  internet: NetworkGrant | None = None
  # A present key with no app account means personal pass through.
  accounts: dict[int, str | None] = field(default_factory=dict)
  groups: dict[int, list[str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Visitor:
  lan: bool
  account: int | None = None


class Token(StrEnum):
  ABSENT = "absent"
  UNCHECKED = "unchecked"
  VALID = "valid"
  INVALID = "invalid"


class Action(StrEnum):
  CHECK_TOKEN = "check token"
  PASS = "pass"
  APP_ACCOUNT = "app account"
  SIGN_IN = "sign in"
  UNAUTHORIZED = "unauthorized"
  FORBIDDEN = "forbidden"
  PAUSED = "paused"


@dataclass(frozen=True, slots=True)
class Permissions:
  signed_in: bool = False
  personal: bool = False
  groups: tuple[str, ...] = ()
  network: NetworkGrant | None = None
  app_account: str | None = None
  fallbacks: tuple[str, ...] = ()
  blocked: Block | None = None
  checks_tokens: bool = False

  @property
  def browser(self):
    return not self.blocked and (
      self.personal or bool(self.groups) or self.network == NetworkGrant.PASS
    )

  @property
  def api(self):
    return self.browser or (not self.blocked and self.network == NetworkGrant.API)

  def request(
    self, kind: apps.PathKind, *, navigating=False, token=Token.ABSENT
  ) -> Action:
    """Call again with the verdict only when CHECK_TOKEN is returned."""
    if self.blocked:
      return Action.PAUSED if self.blocked == Block.PAUSED else Action.FORBIDDEN
    if self.browser:
      # A client carrying its own credentials never inherits a browser identity.
      if self.app_account and token == Token.ABSENT:
        return Action.APP_ACCOUNT
      return Action.PASS
    if self.api and kind in (apps.PathKind.OPEN, apps.PathKind.LOGIN):
      return Action.PASS
    if token != Token.ABSENT:
      if self.api and self.checks_tokens:
        if token == Token.UNCHECKED:
          return Action.CHECK_TOKEN
        if token == Token.VALID:
          return Action.PASS
      return Action.UNAUTHORIZED
    if self.signed_in:
      return Action.FORBIDDEN
    return Action.SIGN_IN if navigating else Action.UNAUTHORIZED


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


def resolve(status: HostStatus, grants: Grants, visitor: Visitor) -> Permissions:
  """Keep matching grants visible even when a switch blocks access."""
  blocked = status.lan if visitor.lan else status.internet
  if status.sign_in is None:
    # No current route to compare against the saved grants.
    return Permissions(blocked=blocked)
  network = grants.lan if visitor.lan else grants.internet
  account = visitor.account
  app_account = grants.accounts.get(account)
  fallbacks = ()
  if network == NetworkGrant.API and not supports_api(status.sign_in):
    network = None
    fallbacks = ("This route no longer declares an API.",)
  if app_account is not None and (
    problem := account_problem(status.sign_in, app_account)
  ):
    app_account = None
    fallbacks += (problem,)
  return Permissions(
    blocked=blocked,
    signed_in=account is not None,
    network=network,
    personal=account in grants.accounts,
    groups=tuple(grants.groups.get(account, ())),
    app_account=app_account,
    fallbacks=fallbacks,
    checks_tokens=status.sign_in.check is not None,
  )
