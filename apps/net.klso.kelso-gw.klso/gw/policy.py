"""Hostname grants. Only the store adapter below resolve() touches gateway state."""

from dataclasses import dataclass
from enum import StrEnum

from db import Access, NetworkGrant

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


def resolve(
  access: Access,
  sign_in: apps.SignIn | None,
  *,
  lan: bool,
  internet_off=False,
  locked_down=False,
  alias=False,
  primary=True,
  signed_in=False,
  personal=False,
  app_account=None,
  groups=(),
) -> Permissions:
  """Resolve the current owner’s grants, including reachability limits."""
  if sign_in is None:
    return Permissions(blocked=Block.MISSING_OWNER)
  if not primary:
    return Permissions(blocked=Block.SECONDARY)
  if alias and access.internet_grant != NetworkGrant.PASS:
    return Permissions(blocked=Block.PRIVATE_TARGET)
  blocked = None
  if access.paused:
    blocked = Block.PAUSED
  elif not lan:
    if internet_off:
      blocked = Block.INTERNET_OFF
    elif not access.internet:
      blocked = Block.ROUTE_OFF
    elif locked_down:
      blocked = Block.LOCKDOWN

  # Aliases serve only the public site, even to a visitor at home.
  if alias:
    return Permissions(network=NetworkGrant.PASS, blocked=blocked)
  network = access.lan_grant if lan else access.internet_grant
  fallbacks = ()
  if network == NetworkGrant.API and not supports_api(sign_in):
    network = None
    fallbacks = ("This route no longer declares an API.",)
  if not signed_in:
    personal, groups = False, ()
  if not personal:
    app_account = None
  elif app_account is not None and (problem := account_problem(sign_in, app_account)):
    app_account = None
    fallbacks += (problem,)
  return Permissions(
    signed_in=signed_in,
    personal=personal,
    groups=groups,
    network=network,
    app_account=app_account,
    fallbacks=fallbacks,
    blocked=blocked,
    checks_tokens=sign_in.check is not None,
  )


class Policy:
  def __init__(self, store, routes):
    self.store = store
    self.routes = routes
    self._version = -1

  def _refresh(self):
    if self._version == self.store.grants_version:
      return
    q = self.store.q
    self._active = {r["id"] for r in q("SELECT id FROM domain_accounts WHERE active")}
    self._accounts = {
      (r["app"], r["host"], r["account"]): r["app_account"]
      for r in q("SELECT * FROM account_grants")
    }
    self._groups = {}
    for r in q(
      "SELECT app, host, account, name FROM group_grants"
      " JOIN group_members USING (group_id) JOIN access_groups ON id = group_id"
      " ORDER BY name"
    ):
      key = r["app"], r["host"], r["account"]
      self._groups.setdefault(key, []).append(r["name"])
    self._aliases = {
      r["host"]: (r["app"], r["target"]) for r in q("SELECT * FROM aliases")
    }
    self._version = self.store.grants_version

  def _owned_sign_in(self, app, host):
    owner = self.routes.by_host(host)
    # by_host normalizes its input. Saved grants require the exact stored name.
    if owner and owner.id == app and host in owner.routes:
      return owner.routes[host].sign_in
    return None

  def _alias_host(self, host):
    domain = self.store.domain_of(host)
    return (
      bool(domain)
      and domain != self.store.sign_in_domain
      and host != domain
      and apps.host_ok(host.removesuffix("." + domain), domain)
      and not self.routes.by_host(host)
    )

  def alias_target(self, host):
    self._refresh()
    return self._aliases.get(host)

  def permissions(self, app, host, *, lan, account=None, locked_down=False):
    self._refresh()
    alias = self._aliases.get(host)
    if alias:
      owner, target = alias
      if owner != app or not self._alias_host(host):
        return Permissions(blocked=Block.INACTIVE_ALIAS)
      host = target
    key = app, host, account
    return resolve(
      self.store.access(app, host),
      self._owned_sign_in(app, host),
      primary=self.store.signs_in(host),
      lan=lan,
      internet_off=bool(self.store.settings.get("internet_off")),
      locked_down=locked_down,
      alias=alias is not None,
      signed_in=account in self._active,
      personal=key in self._accounts,
      app_account=self._accounts.get(key),
      groups=tuple(self._groups.get(key, ())),
    )

  def _write(self, sql, *args):
    rows = self.store.q(sql, *args)
    self.store.grants_version += 1
    return rows

  def add_group(self, name):
    name = name.strip()
    if (
      not name
      or not name.isprintable()
      or name.casefold() in ("everyone on lan", "everyone on the internet")
    ):
      raise ValueError("Choose a distinct name for this group.")
    if self.store.one("SELECT 1 FROM access_groups WHERE name = ?", name):
      raise ValueError(f"There is already a group named {name}.")
    rows = self._write("INSERT INTO access_groups(name) VALUES (?) RETURNING id", name)
    return rows[0]["id"]

  def delete_group(self, group):
    self._write("DELETE FROM access_groups WHERE id=?", group)

  def set_member(self, group, account, member: bool):
    self._write(
      "INSERT INTO group_members VALUES (?, ?) ON CONFLICT DO NOTHING"
      if member
      else "DELETE FROM group_members WHERE group_id=? AND account=?",
      group,
      account,
    )

  def _require_primary(self, app, host):
    sign_in = self._owned_sign_in(app, host)
    if sign_in is None or not self.store.signs_in(host):
      raise ValueError(
        "Choose a current route on the sign-in domain owned by this app."
      )
    return sign_in

  def grant_account(self, app, host, account, app_account=None):
    sign_in = self._require_primary(app, host)
    if app_account is not None and (problem := account_problem(sign_in, app_account)):
      raise ValueError(problem)
    self._write(
      "INSERT INTO account_grants VALUES (?, ?, ?, ?)"
      " ON CONFLICT(app, host, account) DO UPDATE SET app_account=excluded.app_account",
      app,
      host,
      account,
      app_account,
    )

  def revoke_account(self, app, host, account):
    self._write(
      "DELETE FROM account_grants WHERE app=? AND host=? AND account=?",
      app,
      host,
      account,
    )

  def set_group_grant(self, app, host, group, granted: bool):
    if granted:
      self._require_primary(app, host)
    self._write(
      "INSERT INTO group_grants VALUES (?, ?, ?) ON CONFLICT DO NOTHING"
      if granted
      else "DELETE FROM group_grants WHERE app=? AND host=? AND group_id=?",
      app,
      host,
      group,
    )

  def set_network(self, app, host, *, lan: bool, grant: NetworkGrant | None):
    if grant is not None:
      sign_in = self._require_primary(app, host)
      grant = NetworkGrant(grant)
      if grant == NetworkGrant.API and not supports_api(sign_in):
        raise ValueError("This route does not declare an API.")
    self.store.set_network_grant(app, host, lan=lan, grant=grant)

  def add_alias(self, host, app, target):
    self._require_primary(app, target)
    if not self._alias_host(host) or self.alias_target(host):
      raise ValueError("Choose an unused hostname on a secondary domain.")
    if self.store.access(app, target).internet_grant != NetworkGrant.PASS:
      raise ValueError(
        "Grant Everyone on the internet pass through on the target first."
      )
    self._write("INSERT INTO aliases VALUES (?, ?, ?)", host, app, target)

  def delete_alias(self, host):
    self._write("DELETE FROM aliases WHERE host=?", host)
