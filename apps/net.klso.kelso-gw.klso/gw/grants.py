"""Saved grants: create, update and delete them, and build each host's policy
from them. grant_view.py says what they do, for the admin pages."""

from collections import defaultdict

from db import Scope
from policy import Grant, GrantKey, HostPolicy, Level, grant_problem, host_policy


def from_row(row) -> Grant:
  return Grant(
    row["app"],
    row["host"],
    "all" if row["all_accounts"] else row["account"],
    Scope(row["scope"]),
    Level(row["level"]),
    row["app_account"],
    row["id"],
  )


class Policy:
  def __init__(self, store, routes):
    self.store = store
    self.routes = routes
    self._built_from = None
    self._hosts: dict[str, HostPolicy] = {}
    self._counting: dict[tuple[str, str], list[Grant]] = {}

  @property
  def hosts(self) -> dict[str, HostPolicy]:
    """Rebuilt when anything they were built from has changed."""
    store = self.store
    now = (
      store.grants_version,
      store.routes_version,
      store.sign_in_domain,
      bool(store.settings.get("local_off")),
      bool(store.settings.get("internet_off")),
    )
    if now != self._built_from:
      self._hosts = self._build()
      self._built_from = now
    return self._hosts

  def _build(self) -> dict[str, HostPolicy]:
    store = self.store
    counting = defaultdict(list)
    for row in store.grants():
      if row["account"] is None or row["active"]:
        counting[row["app"], row["host"]].append(from_row(row))
    self._counting = dict(counting)
    active = store.active_names()
    return {
      host: host_policy(
        app,
        route,
        store.route_settings(app.id, host),
        counting[app.id, host],
        active_names=active,
        local_off=bool(store.settings.get("local_off")),
        internet_off=bool(store.settings.get("internet_off")),
      )
      if store.signs_in(host)
      else HostPolicy(app, route, primary=False)
      for app in self.routes.loaded().values()
      for host, route in app.routes.items()
    }

  def host(self, host: str) -> HostPolicy | None:
    return self.hosts.get(host)

  def owned(self, app: str, host: str) -> HostPolicy | None:
    """For a saved app and host pair: the route may now be another app's."""
    policy = self.host(host)
    return policy if policy and policy.app.id == app else None

  def counting(self, app: str, host: str) -> list[Grant]:
    """The pair's grants, Anyone's and active accounts'."""
    self.hosts  # noqa: B018  Brings _counting up to date.
    return self._counting.get((app, host), [])

  def browses(self, app, host, network, account=None) -> Grant | None:
    """The grant that opens an ordinary page in a browser, if there is one."""
    policy = self.owned(app, host)
    grant = policy and policy.grant_for(GrantKey(network, account))
    return grant if grant and grant.level is not Level.API else None

  def get(self, gid: int) -> Grant:
    row = self.store.grant(gid)
    if not row:
      raise LookupError("That grant no longer exists.")
    return from_row(row)

  def checked(self, g: Grant, gid: int | None = None) -> Grant:
    """`g` as it would be saved: as a new grant, or in place of `gid`, which
    stays with whoever it is for. Raises if it cannot be."""
    account = g.account if gid is None else self.get(gid).account
    name = g.app_account if g.level is Level.USER else None
    g = g._replace(id=gid, account=account, app_account=name)
    if isinstance(account, int) and not self.store.domain_account(account):
      raise ValueError("That domain account no longer exists.")
    match account is None, g.level:
      case True, Level.USER:
        raise ValueError("Only a domain account can be signed in as an app account.")
      case False, Level.API:
        raise ValueError("App only is for Anyone. Give a domain account Normal.")
    policy = self.owned(g.app, g.host)
    if not policy or not policy.primary:
      raise ValueError(
        "Choose a current route on the sign-in domain owned by this app."
      )
    if problem := grant_problem(policy.route.sign_in, g):
      raise ValueError(problem)
    same = self.store.grant_like(g.app, g.host, account, g.scope)
    if same and same["id"] != gid:
      raise ValueError(
        "There is already a grant to this hostname over that network. Edit that one."
      )
    return g

  def create(self, g: Grant) -> Grant:
    return self._save(self.checked(g))

  def update(self, gid: int, g: Grant) -> Grant:
    return self._save(self.checked(g, gid))

  def _save(self, g: Grant) -> Grant:
    gid = self.store.put_grant(
      g.id, g.app, g.host, g.account, g.scope, g.level.value, g.app_account
    )
    return g._replace(id=gid)

  def delete(self, gid: int) -> Grant:
    g = self.get(gid)
    self.store.delete_grant(gid)
    return g
