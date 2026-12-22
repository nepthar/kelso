"""Build each host's policy from the store, say what a change to it would do,
and validate grants before storage."""

from collections import defaultdict
from enum import StrEnum
from typing import NamedTuple

from db import Access, NetworkGrant, Scope
from policy import (
  SCOPES,
  AccountGrant,
  Grant,
  GrantKey,
  HostPolicy,
  Level,
  Network,
  Saved,
  covers,
  gives,
  grant_problem,
  host_policy,
  strongest,
)
from reach import Preview, section


class Choice(StrEnum):
  NONE = "none"
  API = "api"
  NORMAL = "pass"
  USER = "user"


LEVELS = {
  Choice.API: Level.API,
  Choice.NORMAL: Level.PASS,
  Choice.USER: Level.USER,
}


class GrantChange(NamedTuple):
  """One visitor's grant for one host and scope, as an operator edits it."""

  app: str
  host: str
  # A domain account. None is Anyone.
  account: int | None
  scope: Scope
  choice: Choice
  app_account: str | None = None

  @property
  def says(self) -> Saved:
    return Saved(self.scope, LEVELS[self.choice], self.app_account)


class State(NamedTuple):
  """Whether a saved grant does what it says, labelled as a route's status is."""

  label: str
  tone: str
  note: str = ""


class GrantItem(NamedTuple):
  """One saved grant, as an account's page lists it."""

  grant: GrantChange
  name: str
  state: State
  # The app has the hostname, on the sign-in domain. Otherwise only removable.
  editable: bool


class Orphan(NamedTuple):
  app: str
  host: str
  # The app that has the hostname now, if any.
  owner: str
  # Each with who it is for.
  grants: list[tuple[str, GrantChange]]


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

  def _problem(self, policy: HostPolicy, g: GrantChange) -> str:
    """What the route lacks for this grant."""
    problem = grant_problem(policy.route.sign_in, g.says)
    if problem and g.choice is Choice.USER:
      return f"{problem} They get in, but the gateway cannot sign them in to the app."
    return problem

  def _beaten_by(self, policy, g, saved, network) -> GrantChange | None:
    """The grant that applies on `network` instead, if it gives something else."""
    says = {other.says: other for other in saved}
    best = strongest(covers(says, network))
    sign_in = policy.route.sign_in
    return None if gives(sign_in, best) == gives(sign_in, g.says) else says[best]

  def _state(self, g: GrantChange, active: bool, saved: list[GrantChange]) -> State:
    """`saved` is every grant this visitor has on this host."""
    policy = self._owned(g.app, g.host)
    if not policy or not policy.primary:
      note = "Its app has no route for this hostname on the sign-in domain."
      return State("alert", "danger", note)
    if problem := self._problem(policy, g):
      return State("alert", "danger", problem)
    if not active:
      return State("warning", "warning", "This account is deactivated.")
    access = self.store.route_settings(g.app, g.host)
    off = bool(self.store.settings.get("internet_off"))
    networks = SCOPES[g.scope][1]
    waits = {n: found for n in networks if (found := self._waits(access, off, n))}
    if len(waits) == len(networks):
      # The internet waits for everything the LAN does.
      why = " and ".join(waits[networks[-1]])
      return State("warning", "warning", f"Takes effect once {why}.")
    beaten = {
      n: other for n in networks if (other := self._beaten_by(policy, g, saved, n))
    }
    if beaten:
      return State("warning", "warning", self._beaten_note(beaten, networks))
    # A grant for any network still works on the LAN.
    note = "".join(
      f"Works from {n.value} once {' and '.join(why)}." for n, why in waits.items()
    )
    return State("ok", "ok", note)

  @staticmethod
  def _beaten_note(beaten: dict[Network, GrantChange], networks) -> str:
    def named(g):
      where = {Scope.ANY: "any network", Scope.LAN: "the local network"}
      over = where.get(g.scope, "the internet")
      return f"over {over}" + (f" as {g.app_account}" if g.app_account else "")

    if len(beaten) == len(networks) and len(set(beaten.values())) == 1:
      return f"The grant {named(beaten[networks[0]])} applies instead."
    return " ".join(
      f"From {n.value}, the grant {named(g)} applies instead."
      for n, g in beaten.items()
    )

  def _all_saved(self) -> dict[tuple[str, str], list[tuple[str, bool, GrantChange]]]:
    """By app and host, unrouted pairs too: each grant with the name of who it is
    for and whether they are active. Anyone's come first."""
    found = {
      (app, host): [
        ("Anyone", True, GrantChange(app, host, None, scope, Choice(grant)))
        for scope, grant in access.network_grants()
      ]
      for (app, host), access in self.store.saved_access()
    }
    for g in self.store.account_grants():
      app, host, name = g["app"], g["host"], g["app_account"]
      choice = Choice.NORMAL if name is None else Choice.USER
      grant = GrantChange(app, host, g["account"], Scope(g["scope"]), choice, name)
      found[app, host].append((g["username"], bool(g["active"]), grant))
    return found

  def grants_for(self, account: int | None) -> list[GrantItem]:
    """This visitor's own, by host. None is Anyone."""
    items = []
    for (app, host), saved in self._all_saved().items():
      policy = self._owned(app, host)
      mine = [found for found in saved if found[2].account == account]
      theirs = [g for _, _, g in mine]
      items += [
        GrantItem(
          g, name, self._state(g, active, theirs), bool(policy and policy.primary)
        )
        for name, active, g in mine
      ]
    return sorted(items, key=lambda item: (item.grant.host, item.grant.app))

  def orphans(self) -> list[Orphan]:
    """Saved choices that do nothing: the app no longer has the hostname."""
    return [
      Orphan(
        app,
        host,
        self.host(host).app.id if self.host(host) else "",
        [(name, grant) for name, _, grant in saved],
      )
      for (app, host), saved in sorted(self._all_saved().items())
      if not self._owned(app, host)
      and (saved or self.store.route_settings(app, host) != Access())
    ]

  def broken(self) -> list[tuple[str, int | None, str, str]]:
    """The host, account, its name and the problem of each grant that gives less than it says."""
    names = {None: "Anyone"} | self.names()
    return [
      (host, account, names[account], note)
      for host, policy in sorted(self.hosts.items())
      # A grant for any network warns on both.
      for account, note in dict.fromkeys(
        (key.visitor, note) for key, notes in policy.warnings.items() for note in notes
      )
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

  def _check(self, c: GrantChange) -> None:
    if c.account is not None and not self.store.domain_account(c.account):
      raise ValueError("That domain account no longer exists.")
    match c.account is None, c.choice:
      case _, Choice.NONE:
        if not self.store.has_access(c.app, c.host):
          raise ValueError("This hostname has no saved settings for this app.")
        return
      case True, Choice.USER:
        raise ValueError("Only a domain account can be signed in as an app account.")
      case False, Choice.API:
        raise ValueError("App only is for Anyone. Give a domain account Normal.")
    policy = self._owned(c.app, c.host)
    if not policy or not policy.primary:
      raise ValueError(
        "Choose a current route on the sign-in domain owned by this app."
      )
    if problem := grant_problem(policy.route.sign_in, c.says):
      raise ValueError(problem)

  def save(self, *changes: GrantChange) -> None:
    """All of them, or none."""
    for c in changes:
      self._check(c)
    with self.store._tx():
      for c in changes:
        self._save(c)

  def _save(self, c: GrantChange) -> None:
    app, host, scope, store = c.app, c.host, c.scope, self.store
    match c.account, c.choice:
      case None, Choice.NONE:
        store.set_network_grant(app, host, scope=scope, grant=None)
      case None, choice:
        store.set_network_grant(app, host, scope=scope, grant=NetworkGrant(choice))
      case account, Choice.NONE:
        store.revoke_account(app, host, account, scope=scope)
      case account, choice:
        name = c.app_account if choice is Choice.USER else None
        store.grant_account(app, host, account, name, scope=scope)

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

  def preview_grants(self, *changes: GrantChange) -> list[Preview]:
    """What saving them would do, one for each host. All are for one visitor."""
    by_host = defaultdict(list)
    for c in changes:
      self._check(c)
      by_host[c.app, c.host].append(c)
    return [self._preview_host(*pair, found) for pair, found in by_host.items()]

  def _preview_host(self, app, host, changes: list[GrantChange]) -> Preview:
    account = changes[0].account
    policy = self._owned(app, host)
    if not policy or not policy.primary:
      return Preview(host, [], "This grant does nothing now, so no one loses access.")
    if account is not None and not self.store.domain_account(account)["active"]:
      return Preview(host, [], "This account is deactivated, so nothing changes now.")
    saved = after = self._saved(app, host)
    for c in changes:
      after = self._changed(c, *after)
    return self._preview(
      policy,
      saved,
      after,
      subject=account,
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
