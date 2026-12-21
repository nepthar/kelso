"""Compile saved settings, answer access queries and validate grants before storage."""

from db import NetworkGrant, Scope
from policy import (
  AccountGrant,
  AliasFacts,
  Authorization,
  Closed,
  Facts,
  Grant,
  HostFacts,
  HostPolicy,
  Level,
  Network,
  Pass,
  Table,
  Visitor,
  access,
  account_problem,
  authorize,
  build,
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
  def _compiled(self) -> Table:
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
    return self._table

  def _facts(self) -> Facts:
    store, q = self.store, self.store.q
    return Facts(
      hosts={
        route.host: HostFacts(
          app.id,
          route.sign_in,
          store.signs_in(route.host),
          store.route_settings(app.id, route.host),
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
        r["host"]: AliasFacts(r["app"], r["target"], self._alias_host(r["host"]))
        for r in q("SELECT * FROM aliases")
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

  def host(self, host, network) -> HostPolicy:
    return self._compiled.host(host, network)

  def _hosts(self):
    for (name, network), hp in self._compiled.hosts.items():
      if network is Network.LAN:
        yield name, hp

  def aliases(self):
    for host, hp in self._hosts():
      if hp.is_alias:
        yield host, (hp.app, hp.target)

  def alias_target(self, host):
    hp = self.host(host, Network.LAN)
    return (hp.app, hp.target) if hp.is_alias else None

  def closed(self, app, host, network, locked_down=False):
    table = self._compiled
    if table.host(host, network).app != app:
      return Closed.MISSING_OWNER
    return access(table, host, network, locked_down)

  def authorize(self, host, visitor: Visitor, kind: apps.PathKind) -> Authorization:
    return authorize(self._compiled, host, visitor, kind)

  def browses(self, app, host, network, account=None, locked_down=False) -> Pass | None:
    if self.closed(app, host, network, locked_down):
      return None
    result = self.authorize(host, Visitor(network, account), apps.PathKind.SIGN_IN)
    match result:
      case Pass():
        return result
      case _:
        return None

  def effective(self, app, host, network, account, locked_down=False):
    hp = self.host(host, network)
    why = self.closed(app, host, network, locked_down)
    if why == Closed.MISSING_OWNER:
      return why, Grant(), []
    notes = list(hp.warnings.get(account, ()))
    if hp.network_warning:
      notes.append(hp.network_warning)
    return why, hp.grant_for(account), notes

  def has_grants(self, host, network):
    return self.host(host, network).has_grants

  def offered(self, host):
    hp = self.host(host, Network.INTERNET)
    if hp.is_alias:
      # A withdrawn public grant still reaches the proxy for a 403 while
      # the target Internet switch is on. Never forward a blocked alias.
      return self.store.route_settings(
        hp.app, hp.target
      ).internet and not self.store.settings.get("internet_off")
    return hp.unavailable in (None, Closed.PAUSED)

  def proxy_hosts(self):
    revisions = self.store.revisions
    for host, hp in self._hosts():
      revision = revisions.get(host, "")
      if hp.is_alias:
        if not self.store.domain_of(host):
          continue
        revision += ":" + revisions.get(hp.target, "")
      yield host, hp, revision

  def live_state(self, app, host, locked_down):
    if self.closed(app, host, Network.LAN) == Closed.PAUSED:
      return "Paused"
    states = [
      self.host(host, n) for n in Network if not self.closed(app, host, n, locked_down)
    ]
    if not states:
      return "Closed"
    if any(hp.anyone.level == Level.PASS for hp in states):
      return "Open"
    if any(hp.anyone.level == Level.API for hp in states):
      return "App only"
    return "Protected"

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
    self.store.grant_account(app, host, account, app_account, scope=scope)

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
    if self.host(target, Network.INTERNET).anyone.level != Level.PASS:
      raise ValueError(
        "Grant Everyone on the internet pass through on the target first."
      )
    self.store.add_alias(host, app, target)
