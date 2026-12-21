"""Store hostname grants and compile them for the gateway and admin pages."""

from db import NetworkGrant, Scope
from policy import (
  AccountGrant,
  AliasFacts,
  Authorization,
  Closed,
  Facts,
  HostFacts,
  Level,
  Network,
  Pass,
  Table,
  Visitor,
  access,
  account_problem,
  authorize,
  build,
  held,
  supports_api,
)

import apps


class Policy:
  def __init__(self, store, routes):
    self.store = store
    self.routes = routes
    self._built_from = None
    self._table: Table | None = None

  @property
  def table(self) -> Table:
    self._refresh()
    return self._table

  def _refresh(self):
    """Rebuild when anything the table was built from has changed."""
    store = self.store
    now = (
      store.grants_version,
      store.routes_version,
      store.sign_in_domain,
      bool(store.settings.get("internet_off")),
    )
    if now != self._built_from:
      self._table = build(self._facts())
      self._built_from = now

  def _facts(self) -> Facts:
    store, q = self.store, self.store.q
    self._aliases = {
      r["host"]: (r["app"], r["target"]) for r in q("SELECT * FROM aliases")
    }
    return Facts(
      hosts={
        route.host: HostFacts(
          app.id,
          route.sign_in,
          store.signs_in(route.host),
          store.access(app.id, route.host),
        )
        for app in self.routes.loaded().values()
        for route in app.routes.values()
      },
      accounts={r["id"] for r in q("SELECT id FROM domain_accounts WHERE active")},
      account_grants=[
        AccountGrant(
          r["app"], r["host"], r["account"], r["app_account"], Scope(r["scope"])
        )
        for r in q("SELECT * FROM account_grants")
      ],
      aliases={
        host: AliasFacts(app, target, self._alias_host(host))
        for host, (app, target) in self._aliases.items()
      },
      internet_off=bool(store.settings.get("internet_off")),
    )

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

  # Step one, for a saved app and hostname pair, which may no longer be the owner.
  def access(self, app, host, network: Network, locked_down=False) -> Closed | None:
    served = self.table.hosts.get(host)
    if not served or served.app != app:
      return Closed.MISSING_OWNER
    return access(self.table, host, network, locked_down)

  def visitor(self, network: Network, account=None, token=False) -> Visitor:
    """An account no longer active counts as signed out."""
    known = account if account in self.table.accounts else None
    return Visitor(network, known, token)

  def identity(self, host, visitor):
    return held(self.table, host, visitor).app_account

  # Step two.
  def authorize(self, host, visitor: Visitor, open_path=False) -> Authorization:
    return authorize(self.table, host, visitor, open_path)

  def browses(
    self, app, host, *, lan, account=None, locked_down=False, open_path=False
  ) -> Pass | None:
    """The pass a browser gets on a page, if it gets one: both steps."""
    network = Network.LAN if lan else Network.INTERNET
    if self.access(app, host, network, locked_down):
      return None
    found = self.authorize(host, self.visitor(network, account), open_path)
    return found if isinstance(found, Pass) else None

  def _write(self, sql, *args):
    rows = self.store.q(sql, *args)
    self.store.grants_version += 1
    return rows

  def _require_primary(self, app, host):
    sign_in = self._owned_sign_in(app, host)
    if sign_in is None or not self.store.signs_in(host):
      raise ValueError(
        "Choose a current route on the sign-in domain owned by this app."
      )
    return sign_in

  def grant_account(
    self, app, host, account, app_account=None, *, scope: Scope = Scope.ANY
  ):
    scope = Scope(scope)
    sign_in = self._require_primary(app, host)
    if app_account is not None and (problem := account_problem(sign_in, app_account)):
      raise ValueError(problem)
    self._write(
      "INSERT INTO account_grants VALUES (?, ?, ?, ?, ?)"
      " ON CONFLICT(app, host, account, scope) DO UPDATE SET app_account=excluded.app_account",
      app,
      host,
      account,
      app_account,
      scope,
    )

    self.store.end_host_links(app, host, account)

  def revoke_account(self, app, host, account, *, scope: Scope = Scope.ANY):
    self._write(
      "DELETE FROM account_grants WHERE app=? AND host=? AND account=? AND scope=?",
      app,
      host,
      account,
      scope,
    )

    self.store.end_host_links(app, host, account)

  def set_network(self, app, host, *, scope: Scope, grant: NetworkGrant | None):
    if grant is not None:
      sign_in = self._require_primary(app, host)
      grant = NetworkGrant(grant)
      if grant == NetworkGrant.API and not supports_api(sign_in):
        raise ValueError("This route does not declare an API.")
    self.store.set_network_grant(app, host, scope=scope, grant=grant)

  def add_alias(self, host, app, target):
    self._require_primary(app, target)
    if not self._alias_host(host) or self.alias_target(host):
      raise ValueError("Choose an unused hostname on a secondary domain.")
    if held(self.table, target, Visitor(Network.INTERNET)).level != Level.PASS:
      raise ValueError(
        "Grant Everyone on the internet pass through on the target first."
      )
    self.store.invalidate(host)
    self._write("INSERT INTO aliases VALUES (?, ?, ?)", host, app, target)

  def delete_alias(self, host):
    self.store.invalidate(host)
    self._write("DELETE FROM aliases WHERE host=?", host)
