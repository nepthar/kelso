"""Build each host's policy from the store, say what a change to it would do,
and validate grants before storage."""

from collections import defaultdict
from enum import StrEnum
from typing import NamedTuple

from db import Access, NetworkGrant, Scope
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
from reach import Preview, Reach, reach, section, who_can


class Choice(StrEnum):
  NONE = "none"
  API = "api"
  NORMAL = "pass"
  USER = "user"


class GrantChange(NamedTuple):
  """One visitor's grant for one host and scope, as an operator edits it."""

  app: str
  host: str
  # A domain account. None is Anyone.
  account: int | None
  scope: Scope
  choice: Choice
  app_account: str | None = None


class GrantRow(NamedTuple):
  """One visitor on one host: what is saved, and what that gives them now."""

  app: str
  host: str
  account: int | None
  name: str
  active: bool
  saved: list[GrantChange]
  reaches: dict[Network, Reach]
  notes: list[str]
  # The app has the hostname, on the sign-in domain. Otherwise only removable.
  editable: bool


class Orphan(NamedTuple):
  app: str
  host: str
  # The app that has the hostname now, if any.
  owner: str
  rows: list[GrantRow]


class Policy:
  def __init__(self, store, routes):
    self.store = store
    self.routes = routes
    self._built_from = None
    self._hosts: dict[str, HostPolicy] = {}
    self._account_grants: dict[tuple[str, str], list[AccountGrant]] = {}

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
    self._account_grants = dict(grants)
    return {
      host: host_policy(
        app,
        route,
        store.route_settings(app.id, host),
        grants[app.id, host],
        internet_off=bool(store.settings.get("internet_off")),
      )
      if store.signs_in(host)
      else HostPolicy(app, route, primary=False)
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

  def names(self) -> dict[int, str]:
    return {a["id"]: a["username"] for a in self.store.usernames()}

  def reaches(self, app, host, account) -> dict[Network, Reach]:
    policy = self._owned(app, host)
    return {n: reach(policy, GrantKey(n, account)) for n in Network}

  def who(self, host, network, names) -> str:
    return who_can(self.host(host), network, names)

  def _notes(self, app, host, account) -> list[str]:
    policy = self._owned(app, host)
    found = [
      note
      for network in Network
      for note in (
        policy.warnings.get(GrantKey(network, account), ()) if policy else ()
      )
    ]
    # A grant for any network warns on both.
    return list(dict.fromkeys(found))

  def _row(self, app, host, account, name, active, saved) -> GrantRow:
    policy = self._owned(app, host)
    return GrantRow(
      app,
      host,
      account,
      name,
      active,
      saved,
      self.reaches(app, host, account),
      self._notes(app, host, account),
      bool(policy and policy.primary),
    )

  def rows(self) -> dict[tuple[str, str], list[GrantRow]]:
    """By app and host, inactive pairs too: Anyone, then each account with a grant."""
    saved: dict[tuple, dict[tuple, list[GrantChange]]] = {}
    for (app, host), access in self.store.saved_access():
      saved[app, host] = {
        (None, "Anyone", True): [
          GrantChange(app, host, None, scope, Choice(grant))
          for scope, grant in (
            (Scope.ANY, access.any_grant),
            (Scope.LAN, access.lan_grant),
            (Scope.INTERNET, access.internet_grant),
          )
          if grant
        ]
      }
    for g in self.store.account_grants():
      who = g["account"], g["username"], bool(g["active"])
      choice = Choice.NORMAL if g["app_account"] is None else Choice.USER
      saved[g["app"], g["host"]].setdefault(who, []).append(
        GrantChange(
          g["app"], g["host"], g["account"], Scope(g["scope"]), choice, g["app_account"]
        )
      )
    return {
      pair: [self._row(*pair, *who, changes) for who, changes in visitors.items()]
      for pair, visitors in saved.items()
    }

  def rows_for(self, account) -> list[GrantRow]:
    """Every host an account has a grant for, or gets into through Anyone."""
    found = []
    for pair, visitors in self.rows().items():
      row = next((row for row in visitors if row.account == account), None)
      row = row or self._row(*pair, account, "", True, [])
      if row.saved or any(r.level for r in row.reaches.values()):
        found.append(row)
    return sorted(found, key=lambda row: (not row.saved, row.host, row.app))

  def orphans(self) -> list[Orphan]:
    """Saved choices that do nothing: the app no longer has the hostname."""
    return [
      Orphan(
        app,
        host,
        self.host(host).app.id if self.host(host) else "",
        [row for row in rows if row.saved],
      )
      for (app, host), rows in sorted(self.rows().items())
      if not self._owned(app, host)
      and (
        any(r.saved for r in rows) or self.store.route_settings(app, host) != Access()
      )
    ]

  def broken(self) -> list[tuple[str, str, str]]:
    """The host, visitor and problem of each grant that gives less than it says."""
    names = self.names()
    return [
      (host, names.get(visitor, "Anyone"), note)
      for host, policy in sorted(self.hosts.items())
      for visitor in dict.fromkeys(key.visitor for key in policy.warnings)
      for note in self._notes(policy.app.id, host, visitor)
    ]

  def live_state(self, host, locked_down) -> str:
    policy = self.host(host)
    if policy.paused:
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
    if not policy or not policy.primary:
      raise ValueError(
        "Choose a current route on the sign-in domain owned by this app."
      )
    return policy.route.sign_in

  def _check_account(self, app, host, app_account):
    sign_in = self._require_primary(app, host)
    if app_account is not None and (problem := account_problem(sign_in, app_account)):
      raise ValueError(problem)

  def _check_network(self, app, host, grant):
    sign_in = self._require_primary(app, host)
    if grant == NetworkGrant.API and not supports_api(sign_in):
      raise ValueError("This route does not declare an API.")

  def grant_account(
    self, app, host, account, app_account=None, *, scope: Scope = Scope.ANY
  ):
    self._check_account(app, host, app_account)
    self.store.grant_account(app, host, account, app_account, scope=Scope(scope))

  def set_network(self, app, host, *, scope: Scope, grant: NetworkGrant | None):
    if grant is not None:
      grant = NetworkGrant(grant)
      self._check_network(app, host, grant)
    self.store.set_network_grant(app, host, scope=scope, grant=grant)

  def _check(self, c: GrantChange) -> None:
    if c.account is not None and not self.store.domain_account(c.account):
      raise ValueError("That domain account no longer exists.")
    match c.account is None, c.choice:
      case _, Choice.NONE:
        if (c.app, c.host) not in dict(self.store.saved_access()):
          raise ValueError("This hostname has no saved settings for this app.")
      case True, Choice.USER:
        raise ValueError("Only a domain account can be signed in as an app account.")
      case True, _:
        self._check_network(c.app, c.host, NetworkGrant(c.choice))
      case False, Choice.API:
        raise ValueError("App only is for Anyone. Give a domain account Normal.")
      case False, Choice.USER:
        self._check_account(c.app, c.host, c.app_account or "")
      case False, _:
        self._check_account(c.app, c.host, None)

  def save(self, c: GrantChange) -> None:
    self._check(c)
    match c.account, c.choice:
      case None, Choice.NONE:
        self.set_network(c.app, c.host, scope=c.scope, grant=None)
      case None, choice:
        self.set_network(c.app, c.host, scope=c.scope, grant=NetworkGrant(choice))
      case account, Choice.NONE:
        self.store.revoke_account(c.app, c.host, account, scope=c.scope)
      case account, choice:
        name = c.app_account if choice is Choice.USER else None
        self.grant_account(c.app, c.host, account, name, scope=c.scope)

  # ---- Before saving ---------------------------------------------------------

  def _changed(self, c: GrantChange, access: Access, grants: list[AccountGrant]):
    if c.account is None:
      grant = None if c.choice is Choice.NONE else NetworkGrant(c.choice)
      return access._replace(**{f"{c.scope}_grant": grant}), grants
    kept = [g for g in grants if (g.account, g.scope) != (c.account, c.scope)]
    if c.choice is not Choice.NONE:
      name = c.app_account if c.choice is Choice.USER else None
      kept.append(AccountGrant(c.account, name, c.scope))
    return access, kept

  def preview_grant(self, c: GrantChange) -> Preview:
    self._check(c)
    policy = self._owned(c.app, c.host)
    if not policy or not policy.primary:
      return Preview(c.host, [], "This grant does nothing now, so no one loses access.")
    if c.account is not None and not self.store.domain_account(c.account)["active"]:
      return Preview(c.host, [], "This account is deactivated, so nothing changes now.")
    saved = self._saved(c.app, c.host)
    return self._preview(
      policy,
      saved,
      self._changed(c, *saved),
      subject=c.account,
      # Shown as it will be once the host is open, or a closed host hides it.
      open_as={"paused": False, "internet": True},
    )

  def preview_switch(self, app, host, **switch: bool) -> Preview:
    """`switch` is paused= or internet=."""
    policy = self._owned(app, host)
    if not policy:
      raise ValueError("This route has changed. Reload the page.")
    if not policy.primary:
      return Preview(host, [], "Not on the sign-in domain, so it serves no one.")
    access, grants = self._saved(app, host)
    turning_on = switch == {"internet": True}
    return self._preview(
      policy,
      (access, grants),
      (access._replace(**switch), grants),
      open_as={"paused": False} if turning_on else {},
      nothing="No one has a grant that covers the internet, so no one gets in yet."
      if turning_on
      else "No one's access changes.",
    )

  def preview_internet_on(self) -> list[Preview]:
    """What ending the gateway's own Internet off would open."""
    names, found = self.names(), []
    for host, policy in sorted(self.hosts.items()):
      if not policy.primary:
        continue
      after = host_policy(policy.app, policy.route, *self._saved(policy.app.id, host))
      if opened := section(policy, after, Network.INTERNET, names):
        found.append(Preview(host, [opened]))
    return found

  def _saved(self, app, host) -> tuple[Access, list[AccountGrant]]:
    self.hosts  # noqa: B018  Brings _account_grants up to date.
    return (
      self.store.route_settings(app, host),
      self._account_grants.get((app, host), []),
    )

  def _preview(
    self,
    policy,
    old,
    new,
    *,
    open_as: dict,
    subject=None,
    nothing="No one's access changes.",
  ) -> Preview:
    off = bool(self.store.settings.get("internet_off"))
    names = self.names()

    def built(saved, **how):
      return host_policy(policy.app, policy.route, *saved, **how)

    def opened(saved):
      return built((saved[0]._replace(**open_as), saved[1]))

    sections = []
    for network in Network:
      waits = self._waits(new[0], off, network) if open_as else []
      if waits:
        before, after = opened(old), opened(new)
      else:
        before, after = (built(saved, internet_off=off) for saved in (old, new))
      found = section(before, after, network, names, waits=waits, subject=subject)
      if found:
        sections.append(found)
    return Preview(policy.host, sections, "" if sections else nothing)

  @staticmethod
  def _waits(access: Access, internet_off: bool, network) -> list[str]:
    waits = ["this host is resumed"] if access.paused else []
    if network is Network.INTERNET:
      if not access.internet:
        waits.append("its Internet switch is on")
      if internet_off:
        waits.append("Internet access is enabled for the whole gateway")
    return waits
