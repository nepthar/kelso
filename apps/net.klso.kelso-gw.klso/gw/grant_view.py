"""What the saved grants do and what a change to them would do, for the admin
pages. Reads the store and the policy built from it. Saves nothing."""

from typing import Literal, NamedTuple

from db import Access
from grants import Policy, from_row
from policy import (
  NETWORKS,
  Grant,
  GrantKey,
  HostPolicy,
  Level,
  Network,
  covers,
  gives,
  grant_problem,
  host_policy,
  priority,
  strongest,
)
from reach import OVER, SCOPE_NAMES, Preview, section

Op = Literal["create", "update", "delete"]


class State(NamedTuple):
  """Whether a saved grant does what it says, labelled as a route's status is."""

  label: str
  tone: str
  note: str = ""


class GrantRow(NamedTuple):
  grant: Grant
  # Who it is for.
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
  grants: list[tuple[str, Grant]]


def _comes_to(sign_in, g: Grant) -> tuple | None:
  given = gives(sign_in, g)
  return given and (given.level, given.app_account)


def _waits(access: Access, local_off: bool, internet_off: bool, network) -> list[str]:
  waits = ["this host is resumed"] if access.paused else []
  if network is Network.LAN and local_off:
    waits.append("Local access is enabled")
  if network is Network.INTERNET and internet_off:
    waits.append("Internet access is enabled")
  return waits


class GrantView:
  def __init__(self, policy: Policy):
    self.policy = policy
    self.store = policy.store

  def names(self) -> dict[int, str]:
    return {a["id"]: a["username"] for a in self.store.usernames()}

  def _local_off(self) -> bool:
    return bool(self.store.settings.get("local_off"))

  def _internet_off(self) -> bool:
    return bool(self.store.settings.get("internet_off"))

  # ---- What is saved ---------------------------------------------------------

  def _all_saved(self) -> dict[tuple[str, str], list[tuple[str, bool, Grant]]]:
    """By app and host, unrouted pairs too: each grant with the name of who it is
    for and whether they are active. Anyone's come first."""
    found = {pair: [] for pair, _ in self.store.saved_access()}
    for row in self.store.grants():
      group = row["account"] is None
      name = (
        "All domain accounts"
        if row["all_accounts"]
        else "Anyone"
        if group
        else row["username"]
      )
      found[row["app"], row["host"]].append(
        (name, group or bool(row["active"]), from_row(row))
      )
    return found

  def _host_rows(self, app, host, saved):
    policy = self.policy.owned(app, host)
    editable = bool(policy and policy.primary)
    by_account: dict[int | Literal["all"] | None, list[Grant]] = {}
    for _, _, g in saved:
      by_account.setdefault(g.account, []).append(g)
    for name, active, g in saved:
      theirs = by_account[g.account]
      if isinstance(g.account, int):
        theirs = theirs + by_account.get("all", [])
      yield GrantRow(g, name, self._state(g, active, theirs), editable)

  def all_rows(self) -> list[GrantRow]:
    """Every saved grant, even if its account or route is no longer active."""
    rows = [
      row
      for (app, host), saved in self._all_saved().items()
      for row in self._host_rows(app, host, saved)
    ]
    return sorted(rows, key=lambda r: (r.name.casefold(), r.grant.host, r.grant.app))

  def rows(self, account: int | Literal["all"] | None) -> list[GrantRow]:
    """This visitor's own, by host. None is Anyone."""
    rows = []
    for (app, host), saved in self._all_saved().items():
      rows.extend(
        row for row in self._host_rows(app, host, saved) if row.grant.account == account
      )
    return sorted(rows, key=lambda row: (row.grant.host, row.grant.app))

  def host_rows(self, app: str, host: str) -> list[GrantRow]:
    saved = self._all_saved().get((app, host), [])
    return sorted(
      self._host_rows(app, host, saved),
      key=lambda row: priority(row.grant),
      reverse=True,
    )

  def _state(self, g: Grant, active: bool, theirs: list[Grant]) -> State:
    """`theirs` is every grant this visitor has on this host."""
    policy = self.policy.owned(g.app, g.host)
    if not policy or not policy.primary:
      note = "Its app has no route for this hostname on the sign-in domain."
      return State("alert", "danger", note)
    if problem := grant_problem(policy.route.sign_in, g):
      if g.level is Level.USER:
        problem += " They get in, but the gateway cannot sign them in to the app."
      return State("alert", "danger", problem)
    if not active:
      return State("warning", "warning", "This account is deactivated.")
    access = self.store.route_settings(g.app, g.host)
    networks = NETWORKS[g.scope]
    waits = {
      n: found
      for n in networks
      if (found := _waits(access, self._local_off(), self._internet_off(), n))
    }
    if len(waits) == len(networks):
      why = " and ".join(dict.fromkeys(w for n in networks for w in waits[n]))
      return State("warning", "warning", f"Takes effect once {why}.")
    beaten = {
      n: other for n in networks if (other := self._beaten_by(policy, g, theirs, n))
    }
    if beaten:
      return State("warning", "warning", self._beaten_note(beaten, networks))
    note = "".join(
      f"Works from {n.value} once {' and '.join(why)}." for n, why in waits.items()
    )
    return State("ok", "ok", note)

  @staticmethod
  def _beaten_by(policy: HostPolicy, g: Grant, theirs, network) -> Grant | None:
    """The grant that applies on `network` instead, if it gives something else."""
    best = strongest(covers(theirs, network))
    sign_in = policy.route.sign_in
    return None if _comes_to(sign_in, best) == _comes_to(sign_in, g) else best

  @staticmethod
  def _beaten_note(beaten: dict[Network, Grant], networks) -> str:
    def named(g):
      over = f"over {OVER[g.scope]}"
      if g.account == "all":
        return f"to All domain accounts {over}"
      return over + (f" as {g.app_account}" if g.app_account else "")

    if len(beaten) == len(networks) and len(set(beaten.values())) == 1:
      return f"The grant {named(beaten[networks[0]])} applies instead."
    return " ".join(
      f"From {n.value}, the grant {named(g)} applies instead."
      for n, g in beaten.items()
    )

  def orphans(self) -> list[Orphan]:
    """Saved choices that do nothing: the app no longer has the hostname."""
    return [
      Orphan(
        app,
        host,
        self.policy.host(host).app.id if self.policy.host(host) else "",
        [(name, grant) for name, _, grant in saved],
      )
      for (app, host), saved in sorted(self._all_saved().items())
      if not self.policy.owned(app, host)
      and (saved or self.store.route_settings(app, host) != Access())
    ]

  def broken(self) -> list[tuple[str, int | Literal["all"] | None, str, str]]:
    """The host, account, its name and the problem of each grant that gives less
    than it says."""
    found = []
    for (app, host), saved in self._all_saved().items():
      policy = self.policy.owned(app, host)
      if not policy or not policy.primary:
        continue
      for name, active, g in saved:
        if active and (problem := grant_problem(policy.route.sign_in, g)):
          label = (
            f"{SCOPE_NAMES[g.scope]} · {g.app_account} — " if g.app_account else ""
          )
          found.append((host, g.account, name, label + problem))
    return sorted(found, key=lambda row: row[0])

  def live_state(self, host, locked_down) -> str:
    policy = self.policy.host(host)
    if policy.paused:
      return "Paused"
    networks = [Network.LAN] if locked_down else list(Network)
    anyone = [g.level for n in networks if (g := policy.grants.get(GrantKey(n)))]
    if Level.PASS in anyone:
      return "Open"
    if Level.API in anyone:
      return "App only"
    return "Protected" if policy.sign_in_helps.intersection(networks) else "Closed"

  def access_matrix(
    self,
    loaded_apps: dict,
    lockdowns: dict[str, tuple[str, int]],
    sign_in_key: str,
  ) -> list[dict]:
    """One row per route with Local and Internet cells."""

    def for_network(app, route, counting, network):
      by_visitor: dict[int | Literal["all"] | None, list[Grant]] = {}
      for g in counting:
        if network in NETWORKS[g.scope]:
          by_visitor.setdefault(g.account, []).append(g)
      group = by_visitor.pop(None, [])
      anyone = gives(route.sign_in, strongest(group)) if group else None
      users = 0
      unavailable = False
      for grants in by_visitor.values():
        best = strongest(grants)
        if gives(route.sign_in, best):
          users += 1
          if grant_problem(route.sign_in, best):
            unavailable = True
      alerts = []
      if network is Network.INTERNET and (anyone or users):
        if app.id in lockdowns:
          alerts.append(f"Locked down for {lockdowns[app.id][1]} more min.")
        if (
          users
          and not (anyone and anyone.level is Level.PASS)
          and sign_in_key in lockdowns
        ):
          alerts.append("Domain account sign-in is locked down.")
      return {
        "all_accounts": "all" in by_visitor,
        "users": users,
        "anyone": anyone,
        "unavailable": unavailable,
        "alerts": alerts,
      }

    rows = []
    for app, route in sorted(
      ((a, r) for a in loaded_apps.values() for r in a.routes.values()),
      key=lambda pair: (pair[0].name.casefold(), pair[1].host),
    ):
      hp = self.policy.host(route.host)
      paused = hp.paused if hp else self.store.route_settings(app.id, route.host).paused
      counting = self.policy.counting(app.id, route.host) if hp and hp.primary else []
      cells = {
        "lan": for_network(app, route, counting, Network.LAN),
        "internet": for_network(app, route, counting, Network.INTERNET),
      }
      rows.append({"app": app, "route": route, "paused": paused, "cells": cells})
    return rows

  # ---- What a change would do ------------------------------------------------

  def test(self, op: Op, gid: int | None, g: Grant | None) -> list[Preview]:
    """What creating `g`, putting it in place of grant `gid`, or deleting `gid`
    would do, one for each host it touches. Raises what saving it would."""
    match op:
      case "create":
        old, new = None, self.policy.checked(g)
      case "update":
        old, new = self.policy.get(gid), self.policy.checked(g, gid)
      case "delete":
        old, new = self.policy.get(gid), None
    pairs = dict.fromkeys((x.app, x.host) for x in (old, new) if x)
    previews = [self._test_host(app, host, old, new) for app, host in pairs]
    if new is not None and isinstance(new.account, int) and len(previews) == 1:
      preview = previews[0]
      previews[0] = preview._replace(summary=preview.addition_summary(new))
    return previews

  def _test_host(self, app, host, old: Grant | None, new: Grant | None) -> Preview:
    account = (old or new).account
    policy = self.policy.owned(app, host)
    if not policy or not policy.primary:
      return Preview(host, [], "This grant does nothing now, so no one loses access.")
    if isinstance(account, int) and not self.store.domain_account(account)["active"]:
      return Preview(host, [], "This account is deactivated, so nothing changes now.")
    access = self.store.route_settings(app, host)
    saved = self.policy.counting(app, host)
    here = [x for x in (old, new) if x and (x.app, x.host) == (app, host)]
    after = [g for g in saved if not old or g.id != old.id]
    if new in here:
      after.append(new)
    nothing = (
      "No active account changes now; applies to accounts added or activated later."
      if account == "all" and new is not None
      else "No active account changes now; future accounts will not get this access."
      if account == "all"
      else "No one's access changes."
    )
    return self._preview(
      policy,
      (access, saved),
      (access, after),
      subject=account if isinstance(account, int) else None,
      # Their other grants may cover a network this one never touches.
      touched={n for x in here for n in NETWORKS[x.scope]},
      # Shown as it will be once the host is open, or a closed host hides it.
      open_as={"paused": False},
      nothing=nothing,
    )

  def test_switch(self, app, host, *, paused: bool) -> Preview:
    policy = self.policy.owned(app, host)
    if not policy:
      raise ValueError("This route has changed. Reload the page.")
    if not policy.primary:
      return Preview(host, [], "Not on the sign-in domain, so it serves no one.")
    access, grants = (
      self.store.route_settings(app, host),
      self.policy.counting(app, host),
    )
    return self._preview(
      policy,
      (access, grants),
      (access._replace(paused=paused), grants),
      open_as={},
      nothing="No one's access changes.",
    )

  def test_network_on(self, network: Network) -> list[Preview]:
    """What turning Local or Internet back on would open."""
    names, found = self.names(), []
    active = self.store.active_names()
    local_off = False if network is Network.LAN else self._local_off()
    internet_off = False if network is Network.INTERNET else self._internet_off()
    for host, policy in sorted(self.policy.hosts.items()):
      if not policy.primary:
        continue
      app = policy.app.id
      after = host_policy(
        policy.app,
        policy.route,
        self.store.route_settings(app, host),
        self.policy.counting(app, host),
        active_names=active,
        local_off=local_off,
        internet_off=internet_off,
      )
      if opened := section(policy, after, network, names):
        found.append(Preview(host, [opened]))
    return found

  def as_json(self, *previews: Preview) -> list[dict]:
    def reached(r):
      return {"text": r.text, "why": r.why}

    return [
      {
        "host": p.host,
        "note": p.note,
        "summary": p.summary,
        "sections": [
          {
            "network": s.network,
            "waits": s.waits,
            "who": s.who,
            "exposes": s.exposes and s.exposes.value,
            "paths": s.paths,
            "shifts": [
              {
                "names": shift.names,
                "what": shift.what,
                "tone": shift.tone,
                # None when nothing changes for them.
                "before": None
                if shift.before.same(shift.after)
                else reached(shift.before),
                "after": reached(shift.after),
              }
              for shift in s.shifts
            ],
          }
          for s in p.sections
        ],
      }
      for p in previews
    ]

  def _preview(
    self,
    policy,
    old,
    new,
    *,
    open_as: dict,
    subject=None,
    touched=frozenset(Network),
    nothing="No one's access changes.",
  ) -> Preview:
    local_off, internet_off = self._local_off(), self._internet_off()
    names = self.names()

    active = self.store.active_names()

    def built(saved, **how):
      return host_policy(policy.app, policy.route, *saved, active_names=active, **how)

    def opened(saved):
      return built((saved[0]._replace(**open_as), saved[1]))

    sections = []
    for network in Network:
      waits = _waits(new[0], local_off, internet_off, network) if open_as else []
      if waits:
        before, after = opened(old), opened(new)
      else:
        before, after = (
          built(saved, local_off=local_off, internet_off=internet_off)
          for saved in (old, new)
        )
      about = subject if network in touched else None
      found = section(before, after, network, names, waits=waits, subject=about)
      if found:
        sections.append(found)
    return Preview(policy.host, sections, "" if sections else nothing)
