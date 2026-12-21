"""Build each host's policy from the store, and validate grants before storage."""

from collections import defaultdict

from db import NetworkGrant, Scope
from policy import (
  AccountGrant,
  Grant,
  GrantKey,
  HostPolicy,
  Level,
  Network,
  account_problem,
  host_policy,
  supports_api,
)


class Policy:
  def __init__(self, store, routes):
    self.store = store
    self.routes = routes
    self._built_from = None
    self._hosts: dict[str, HostPolicy] = {}

  @property
  def hosts(self) -> dict[str, HostPolicy]:
    """Rebuilt when anything they were built from has changed."""
    store = self.store
    now = (
      store.grants_version,
      store.routes_version,
      store.sign_in_domain,
      bool(store.settings.get("internet_off")),
    )
    if now != self._built_from:
      self._hosts = self._build()
      self._built_from = now
    return self._hosts

  def _build(self) -> dict[str, HostPolicy]:
    store = self.store
    grants = defaultdict(list)
    for r in store.q(
      "SELECT g.* FROM account_grants g JOIN domain_accounts a ON a.id = g.account"
      " WHERE a.active"
    ):
      grants[r["app"], r["host"]].append(
        AccountGrant(r["account"], r["app_account"], Scope(r["scope"]))
      )
    return {
      host: host_policy(
        app,
        route,
        store.route_settings(app.id, host),
        grants[app.id, host],
        internet_off=bool(store.settings.get("internet_off")),
      )
      # Routes are served on the sign-in domain only.
      if store.signs_in(host)
      else HostPolicy(app, route)
      for app in self.routes.loaded().values()
      for host, route in app.routes.items()
    }

  def host(self, host: str) -> HostPolicy | None:
    return self.hosts.get(host)

  def _owned(self, app: str, host: str) -> HostPolicy | None:
    """For a saved app and host pair: the route may now be another app's."""
    policy = self.host(host)
    return policy if policy and policy.app.id == app else None

  def browses(self, app, host, network, account=None) -> Grant | None:
    """The grant that opens an ordinary page in a browser, if there is one."""
    policy = self._owned(app, host)
    grant = policy and policy.grant_for(GrantKey(network, account))
    return grant if grant and grant.level is not Level.API else None

  # ---- For the admin pages ---------------------------------------------------

  def effective(self, app, host, network, account) -> tuple[str, list[str]]:
    """What an account gets on a network, in words, and what is wrong with it."""
    policy = self._owned(app, host)
    if not policy:
      return "missing route or owner", []
    keys = GrantKey(network, account), GrantKey(network)
    notes = [note for key in keys for note in policy.warnings.get(key, ())]
    grant = policy.grant_for(keys[0])
    if not grant:
      return self._why_none(policy, network), notes
    if grant.app_account:
      return f"Sign in as {grant.app_account}", notes
    return grant.level.value, notes

  def _why_none(self, policy, network) -> str:
    if not self.store.signs_in(policy.host):
      return "Not on the sign-in domain"
    if self.paused(policy.host):
      return "Paused"
    if network is Network.INTERNET and not self.offered(policy.host):
      return "Internet off"
    return "No access"

  def paused(self, host) -> bool:
    policy = self.host(host)
    return self.store.route_settings(policy.app.id, host).paused

  def offered(self, host) -> bool:
    """Whether the internet may reach it, if only to hear that it is closed."""
    policy = self.host(host)
    return (
      self.store.signs_in(host)
      and self.store.route_settings(policy.app.id, host).internet
      and not self.store.settings.get("internet_off")
    )

  def live_state(self, host, locked_down) -> str:
    policy = self.host(host)
    if self.store.signs_in(host) and self.paused(host):
      return "Paused"
    networks = [Network.LAN] if locked_down else list(Network)
    anyone = [policy.grants.get(GrantKey(n)) for n in networks]
    if Grant(Level.PASS) in anyone:
      return "Open"
    if Grant(Level.API) in anyone:
      return "App only"
    return "Protected" if policy.sign_in_helps.intersection(networks) else "Closed"

  # ---- Saving ----------------------------------------------------------------

  def _require_primary(self, app, host):
    policy = self._owned(app, host)
    if not policy or not self.store.signs_in(host):
      raise ValueError(
        "Choose a current route on the sign-in domain owned by this app."
      )
    return policy.route.sign_in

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
