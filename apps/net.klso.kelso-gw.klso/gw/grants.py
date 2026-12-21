"""Store hostname grants and compile them for the gateway and admin pages."""

from db import NetworkGrant
from policy import (
  Block,
  Grants,
  HostStatus,
  Visitor,
  account_problem,
  resolve,
  route_status,
  supports_api,
)

import apps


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
    self._grants = {
      key: Grants(access.lan_grant, access.internet_grant)
      for key, access in self.store.saved_access()
    }
    for r in q("SELECT * FROM account_grants"):
      grants = self._grants[r["app"], r["host"]]
      grants.accounts[r["account"]] = r["app_account"]
    for r in q(
      "SELECT app, host, account, name FROM group_grants"
      " JOIN group_members USING (group_id) JOIN access_groups ON id = group_id"
      " ORDER BY name"
    ):
      grants = self._grants[r["app"], r["host"]]
      grants.groups.setdefault(r["account"], []).append(r["name"])
    self._aliases = {
      r["host"]: (r["app"], r["target"]) for r in q("SELECT * FROM aliases")
    }
    # An alias is public on both networks or neither. Never copy identities.
    self._public_aliases = {
      (app, host): Grants(NetworkGrant.PASS, NetworkGrant.PASS)
      for host, (app, target) in self._aliases.items()
      if self._grants[app, target].internet == NetworkGrant.PASS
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

  def aliases(self):
    self._refresh()
    return self._aliases.items()

  def alias_target(self, host):
    self._refresh()
    return self._aliases.get(host)

  def status(self, app, host, *, locked_down=False) -> HostStatus:
    self._refresh()
    alias = self._aliases.get(host)
    if alias:
      owner, target = alias
      if owner != app or not self._alias_host(host):
        return HostStatus.unavailable(Block.INACTIVE_ALIAS)
    else:
      target = host

    sign_in = self._owned_sign_in(app, target)
    if sign_in is None:
      return HostStatus.unavailable(Block.MISSING_OWNER)
    if not self.store.signs_in(target):
      return HostStatus.unavailable(Block.SECONDARY)
    if alias and (app, host) not in self._public_aliases:
      return HostStatus.unavailable(Block.PRIVATE_TARGET)
    return route_status(
      sign_in,
      self.store.access(app, target),
      internet_off=bool(self.store.settings.get("internet_off")),
      locked_down=locked_down,
    )

  def grants(self, app, host) -> Grants:
    self._refresh()
    sources = self._public_aliases if host in self._aliases else self._grants
    return sources.get((app, host)) or Grants()

  def visitor(self, *, lan, account=None) -> Visitor:
    self._refresh()
    return Visitor(lan, account if account in self._active else None)

  def permissions(self, app, host, *, lan, account=None, locked_down=False):
    return resolve(
      self.status(app, host, locked_down=locked_down),
      self.grants(app, host),
      self.visitor(lan=lan, account=account),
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

  def _invalidate_group(self, group):
    for row in self.store.q("SELECT host FROM group_grants WHERE group_id=?", group):
      self.store.invalidate(row["host"])

  def delete_group(self, group):
    self._invalidate_group(group)
    self._write("DELETE FROM access_groups WHERE id=?", group)

  def set_member(self, group, account, member: bool):
    self._invalidate_group(group)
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

    self.store.end_host_links(app, host, account)

  def revoke_account(self, app, host, account):
    self._write(
      "DELETE FROM account_grants WHERE app=? AND host=? AND account=?",
      app,
      host,
      account,
    )

    self.store.end_host_links(app, host, account)

  def set_group_grant(self, app, host, group, granted: bool):
    self.store.invalidate(host)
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
    self.store.invalidate(host)
    self._write("INSERT INTO aliases VALUES (?, ?, ?)", host, app, target)

  def delete_alias(self, host):
    self.store.invalidate(host)
    self._write("DELETE FROM aliases WHERE host=?", host)
