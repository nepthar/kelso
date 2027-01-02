"""Who can connect, why, and what a change would do to that, in words.
Pure functions over HostPolicy: the admin pages ask, requests never do."""

from typing import NamedTuple

from db import Scope
from policy import NETWORKS, RANK, Grant, GrantKey, HostPolicy, Level, Network

NETWORK_NAMES = {Network.LAN: "Local", Network.INTERNET: "Internet"}
SCOPE_NAMES = {Scope.ANY: "Any network", Scope.LAN: "Local", Scope.INTERNET: "Internet"}
# As a sentence says it: "over the local network".
OVER = {
  Scope.ANY: "any network",
  Scope.LAN: Network.LAN.value,
  Scope.INTERNET: Network.INTERNET.value,
}


class Reach(NamedTuple):
  level: Level | None = None
  app_account: str | None = None
  # Which grant gives it, or what stands in the way.
  why: str = ""

  @property
  def text(self) -> str:
    match self.level:
      case None:
        return "No access"
      case Level.USER:
        return f"Sign in as {self.app_account}"
      case Level.API:
        return "App only"
      case Level.PASS:
        return "Normal"

  def same(self, other: "Reach") -> bool:
    return (self.level, self.app_account) == (other.level, other.app_account)


class Shift(NamedTuple):
  names: list[str]
  what: str
  tone: str
  before: Reach
  after: Reach


class Section(NamedTuple):
  """What a change does on one network."""

  network: str
  # Saved now, but nothing happens until these are so.
  waits: list[str]
  shifts: list[Shift]
  # Who can connect once it is saved, and once nothing is waited for.
  who: str
  # What Anyone newly has from the internet.
  exposes: Level | None = None
  # What that lets app clients do, a line for each kind.
  paths: tuple[str, ...] = ()


class Preview(NamedTuple):
  host: str
  sections: list[Section]
  note: str = ""
  summary: str = ""

  def addition_summary(self, grant: Grant) -> str:
    if not self.only_adds(grant):
      return ""
    username = self.sections[0].shifts[0].names[0]
    where = (
      "on the local network and over the internet"
      if grant.scope is Scope.ANY
      else f"over {OVER[grant.scope]}"
    )
    how = (
      f"In a browser, they’ll be signed in to “{grant.app_account}” without its password."
      if grant.app_account
      else "They’ll still need to sign in if the app asks."
    )
    return f"{username} can open {self.host} {where}. {how}"

  def only_adds(self, grant: Grant) -> bool:
    if self.note or len(self.sections) != len(NETWORKS[grant.scope]):
      return False
    for section in self.sections:
      if section.waits or section.exposes or len(section.shifts) != 1:
        return False
      shift = section.shifts[0]
      if shift.before.level or not shift.after.same(
        Reach(grant.level, grant.app_account)
      ):
        return False
    return True


def client_paths(sign_in) -> list[str]:
  """What a route lets app clients do without a browser sign-in."""

  def counted(paths, what):
    return f"{len(paths)} {what}{'' if len(paths) == 1 else 's'}: {', '.join(paths)}"

  said = []
  if sign_in.open_paths:
    said.append(counted(sign_in.open_paths, "public endpoint"))
  if sign_in.login_paths:
    said.append(counted(sign_in.login_paths, "sign-in endpoint"))
  if sign_in.check:
    said.append(f"Accepts the app's own tokens via {sign_in.check.path}")
  return said


def closed(policy: HostPolicy, network: Network) -> str:
  if policy.paused:
    return "paused"
  if network is Network.LAN and policy.local_off:
    return "Local off"
  if network is Network.INTERNET and policy.internet_off:
    return "Internet off"
  return ""


def reach(policy: HostPolicy, who: GrantKey) -> Reach:
  grant = policy.grant_for(who)
  if not grant:
    return Reach(why=closed(policy, who.network))
  own = who.visitor is not None and policy.grants.get(who)
  anyone = policy.grants.get(GrantKey(who.network))
  match bool(own), bool(anyone):
    case _ if grant.account == "all":
      why = "through All domain accounts"
    case _ if who.visitor is None:
      why = ""
    case True, True if own.level is anyone.level:
      why = "own grant, and through Anyone"
    case True, _:
      why = "own grant"
    case _:
      why = "through Anyone"
  return Reach(grant.level, grant.app_account, why)


def who_can(policy: HostPolicy, network: Network, names: dict[int, str]) -> str:
  if shut := closed(policy, network):
    return f"No one ({shut})"
  anyone = policy.grants.get(GrantKey(network))
  if anyone and anyone.level is Level.PASS:
    return "Anyone"
  people = sorted(
    names.get(key.visitor, "?")
    for key in policy.grants
    if key.network is network and key.visitor is not None
  )
  if anyone:
    people.append("app clients")
  return ", ".join(people) or "No one"


def _what(before: Reach, after: Reach) -> tuple[str, str]:
  if before.same(after):
    return "Unchanged", ""
  match RANK[before.level], RANK[after.level]:
    case 0, _:
      return "New access", "ok"
    case _, 0:
      return "No more access", "danger"
    case old, new if new > old:
      return "More access", "ok"
    case old, new if new < old:
      return "Less access", "warning"
    case _:
      return "Different app account", "attention"


def compare(
  before: HostPolicy,
  after: HostPolicy,
  network: Network,
  names: dict[int, str],
  subject: int | None = None,
) -> list[Shift]:
  """Everyone whose access differs, and `subject` even if theirs does not.
  Accounts with no grant of their own are what Anyone's row says."""
  visitors = {
    key.visitor
    for key in (*before.grants, *after.grants)
    if key.network is network and key.visitor is not None
  }
  shifts: dict[tuple, Shift] = {}
  for visitor in [None, *sorted(visitors, key=lambda v: names.get(v, ""))]:
    key = GrantKey(network, visitor)
    old, new = reach(before, key), reach(after, key)
    if old.same(new) and (visitor is None or visitor != subject):
      continue
    name = "Anyone" if visitor is None else names.get(visitor, "?")
    shifts.setdefault((old, new), Shift([], *_what(old, new), old, new)).names.append(
      name
    )
  return list(shifts.values())


def section(before, after, network, names, *, waits=(), subject=None) -> Section | None:
  shifts = compare(before, after, network, names, subject)
  if not shifts:
    return None
  anyone = GrantKey(network)
  old, new = reach(before, anyone), reach(after, anyone)
  if network is not Network.INTERNET or RANK[new.level] <= RANK[old.level]:
    return Section(
      NETWORK_NAMES[network], list(waits), shifts, who_can(after, network, names)
    )
  # Opening to the whole internet is worth a second look, however welcome.
  shifts = [
    s._replace(tone="warning") if (s.before, s.after) == (old, new) else s
    for s in shifts
  ]
  return Section(
    NETWORK_NAMES[network],
    list(waits),
    shifts,
    who_can(after, network, names),
    new.level,
    tuple(client_paths(after.route.sign_in)) if new.level is Level.API else (),
  )
