"""What the saved grants do and what a change to them would do, for the admin
pages. Reads the store and the policy built from it. Saves nothing."""

from typing import Literal, NamedTuple

from db import Access, Scope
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
  strongest,
)
from reach import Preview, section

SCOPE_NAMES = {Scope.ANY: "Any", Scope.LAN: "Local", Scope.INTERNET: "Internet"}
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


def _waits(access: Access, internet_off: bool, network) -> list[str]:
  waits = ["this host is resumed"] if access.paused else []
  if network is Network.INTERNET:
    if not access.internet:
      waits.append("its Internet switch is on")
    if internet_off:
      waits.append("Internet access is enabled for the whole gateway")
  return waits


class GrantView:
  def __init__(self, policy: Policy):
    self.policy = policy
    self.store = policy.store

  def names(self) -> dict[int, str]:
    return {a["id"]: a["username"] for a in self.store.usernames()}

  def _internet_off(self) -> bool:
    return bool(self.store.settings.get("internet_off"))

  # ---- What is saved ---------------------------------------------------------

  def _all_saved(self) -> dict[tuple[str, str], list[tuple[str, bool, Grant]]]:
    """By app and host, unrouted pairs too: each grant with the name of who it is
    for and whether they are active. Anyone's come first."""
    found = {pair: [] for pair, _ in self.store.saved_access()}
    for row in self.store.grants():
      anyone = row["account"] is None
      name = "Anyone" if anyone else row["username"]
      found[row["app"], row["host"]].append(
        (name, anyone or bool(row["active"]), from_row(row))
      )
    return found

  def rows(self, account: int | None) -> list[GrantRow]:
    """This visitor's own, by host. None is Anyone."""
    rows = []
    for (app, host), saved in self._all_saved().items():
      policy = self.policy.owned(app, host)
      mine = [found for found in saved if found[2].account == account]
      theirs = [g for _, _, g in mine]
      rows += [
        GrantRow(
          g, name, self._state(g, active, theirs), bool(policy and policy.primary)
        )
        for name, active, g in mine
      ]
    return sorted(rows, key=lambda row: (row.grant.host, row.grant.app))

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
      n: found for n in networks if (found := _waits(access, self._internet_off(), n))
    }
    if len(waits) == len(networks):
      # The internet waits for everything the LAN does.
      why = " and ".join(waits[networks[-1]])
      return State("warning", "warning", f"Takes effect once {why}.")
    beaten = {
      n: other for n in networks if (other := self._beaten_by(policy, g, theirs, n))
    }
    if beaten:
      return State("warning", "warning", self._beaten_note(beaten, networks))
    # A grant for any network still works on the LAN.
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
      where = {Scope.ANY: "any network", Scope.LAN: "the local network"}
      over = where.get(g.scope, "the internet")
      return f"over {over}" + (f" as {g.app_account}" if g.app_account else "")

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

  def broken(self) -> list[tuple[str, int | None, str, str]]:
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
    return [self._test_host(app, host, old, new) for app, host in pairs]

  def _test_host(self, app, host, old: Grant | None, new: Grant | None) -> Preview:
    account = (old or new).account
    policy = self.policy.owned(app, host)
    if not policy or not policy.primary:
      return Preview(host, [], "This grant does nothing now, so no one loses access.")
    if account is not None and not self.store.domain_account(account)["active"]:
      return Preview(host, [], "This account is deactivated, so nothing changes now.")
    access = self.store.route_settings(app, host)
    saved = self.policy.counting(app, host)
    after = [g for g in saved if not old or g.id != old.id]
    if new and (new.app, new.host) == (app, host):
      after.append(new)
    return self._preview(
      policy,
      (access, saved),
      (access, after),
      subject=account,
      # Shown as it will be once the host is open, or a closed host hides it.
      open_as={"paused": False, "internet": True},
    )

  def test_switch(self, app, host, **switch: bool) -> Preview:
    """`switch` is paused= or internet=."""
    policy = self.policy.owned(app, host)
    if not policy:
      raise ValueError("This route has changed. Reload the page.")
    if not policy.primary:
      return Preview(host, [], "Not on the sign-in domain, so it serves no one.")
    access, grants = (
      self.store.route_settings(app, host),
      self.policy.counting(app, host),
    )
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

  def test_internet_on(self) -> list[Preview]:
    """What ending the gateway's own Internet off would open."""
    names, found = self.names(), []
    for host, policy in sorted(self.policy.hosts.items()):
      if not policy.primary:
        continue
      app = policy.app.id
      after = host_policy(
        policy.app,
        policy.route,
        self.store.route_settings(app, host),
        self.policy.counting(app, host),
      )
      if opened := section(policy, after, Network.INTERNET, names):
        found.append(Preview(host, [opened]))
    return found

  def as_json(self, *previews: Preview) -> list[dict]:
    def reached(r):
      return {"text": r.text, "why": r.why}

    def paths(host):
      sign_in = self.policy.host(host).route.sign_in
      return {
        "open": list(sign_in.open_paths),
        "login": list(sign_in.login_paths),
        "check": sign_in.check.path if sign_in.check else None,
      }

    return [
      {
        "host": p.host,
        "note": p.note,
        "sections": [
          {
            "network": s.network,
            "waits": s.waits,
            "who": s.who,
            "exposes": s.exposes and s.exposes.value,
            # What app clients get without a browser sign-in.
            "paths": paths(p.host) if s.exposes is Level.API else None,
            "shifts": [
              {
                "names": shift.names,
                "what": shift.what,
                "tone": shift.tone,
                "before": reached(shift.before),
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
    nothing="No one's access changes.",
  ) -> Preview:
    off = self._internet_off()
    names = self.names()

    def built(saved, **how):
      return host_policy(policy.app, policy.route, *saved, **how)

    def opened(saved):
      return built((saved[0]._replace(**open_as), saved[1]))

    sections = []
    for network in Network:
      waits = _waits(new[0], off, network) if open_as else []
      if waits:
        before, after = opened(old), opened(new)
      else:
        before, after = (built(saved, internet_off=off) for saved in (old, new))
      found = section(before, after, network, names, waits=waits, subject=subject)
      if found:
        sections.append(found)
    return Preview(policy.host, sections, "" if sections else nothing)
