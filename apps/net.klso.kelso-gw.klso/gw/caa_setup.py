"""Setting a domain's CAA record at Cloudflare: what it would take, shown before
any of it is done, and what public DNS makes of it after. lookups says which
records pass."""

import hashlib
import json
from enum import Enum, auto
from typing import NamedTuple

from cloudflare import Cloudflare, Listed, Zone
from lookups import (
  Property,
  Verdict,
  Wrong,
  caa_value,
  check_records,
  judge,
  stops_every_ca,
)


class Fate(Enum):
  KEEP = auto()
  CHANGE = auto()
  REMOVE = auto()


class Removal(NamedTuple):
  record: Listed
  why: str


class Plan(NamedTuple):
  domain: str
  zone: Zone
  ours: Property
  keep: list[Listed]
  change: Listed | None
  remove: list[Removal]
  add: bool
  # Of all this was worked out from, so a Confirm can only mean what was shown.
  digest: str

  @property
  def done(self) -> bool:
    return not (self.add or self.change or self.remove)


def refusal(self_signed: bool, token: str) -> str:
  match self_signed, bool(token):
    case True, _:
      return "This gateway's certificates are self-signed, so there is no CA to name."
    case _, False:
      return "This domain has no Cloudflare token. Add domain, with its name, sets one."
    case _:
      return ""


def _allows_us(records: list[Property], tag: str, issuer: str, account: str) -> bool:
  return any(
    r.tag == tag and judge(r.value, issuer, account)[0] is Verdict.OURS for r in records
  )


def _fate(says: Property, issuer: str, account: str, wild_ours: bool) -> Fate:
  if says.tag not in ("issue", "issuewild"):
    return Fate.REMOVE if stops_every_ca(says) else Fate.KEEP
  match says.tag, judge(says.value, issuer, account)[0], wild_ours:
    case _, Verdict.OURS, _:
      return Fate.KEEP
    case "issue", Verdict.NOBODY, _:
      return Fate.KEEP
    # Alone it would forbid the gateway's own wildcard certificate.
    case "issuewild", Verdict.NOBODY, True:
      return Fate.KEEP
    case "issue", Verdict.OTHER_ACCOUNT, _:
      return Fate.CHANGE
    case _:
      return Fate.REMOVE


def _why(says: Property, issuer: str, account: str) -> str:
  if stops_every_ca(says):
    return "It is critical and unknown, which stops every CA."
  verdict, found = judge(says.value, issuer, account)
  what = "wildcard certificates" if says.tag == "issuewild" else "certificates"
  match verdict:
    case Verdict.OTHER_CA:
      return f"It lets {found} issue {what}."
    case Verdict.ANY_METHOD:
      return f"It lets {found} issue {what} without DNS-01, which whoever runs a relay could pass."
    case Verdict.OTHER_ACCOUNT:
      return f"It lets another account with {found} get {what}."
    case Verdict.NOBODY:
      return "It lets no CA issue wildcard certificates, and the gateway needs one."
    case _:
      return f"A CA may not be able to read it: {found}."


def make_plan(
  domain: str, zone: Zone, listed: list[Listed], issuer: str, account: str
) -> Plan:
  ours = Property(0, "issue", caa_value(issuer, account))
  # Cloudflare promises no order, and which record is changed follows from it.
  listed = sorted(listed)
  records = [r.says for r in listed]
  wild_ours = _allows_us(records, "issuewild", issuer, account)
  fates = [(r, _fate(r.says, issuer, account, wild_ours)) for r in listed]
  present = _allows_us(records, "issue", issuer, account)
  old = [r for r, fate in fates if fate is Fate.CHANGE]
  change = old[0] if old and not present else None
  seen = [zone.id, domain, ours, listed]
  return Plan(
    domain,
    zone,
    ours,
    keep=[r for r, fate in fates if fate is Fate.KEEP],
    change=change,
    remove=[
      Removal(r, _why(r.says, issuer, account))
      for r, fate in fates
      if fate is not Fate.KEEP and r is not change
    ],
    add=not present and not change,
    digest=hashlib.sha256(json.dumps(seen).encode()).hexdigest(),
  )


async def write(client: Cloudflare, plan: Plan) -> None:
  await client.write(
    plan.zone,
    plan.domain,
    plan.ours,
    add=plan.add,
    change=plan.change and plan.change.id,
    remove=[r.record.id for r in plan.remove],
  )


class Step(Enum):
  SHOW = auto()
  STALE = auto()
  APPLY = auto()


def step(confirmed: str | None, plan: Plan) -> Step:
  """confirmed is the digest of the plan the operator agreed to, if any."""
  match confirmed is not None, plan.done, confirmed == plan.digest:
    case False, _, _:
      return Step.SHOW
    case True, True, _:
      return Step.SHOW
    case True, False, False:
      return Step.STALE
    case _:
      return Step.APPLY


class Public(Enum):
  RIGHT = auto()
  # Records the gateway's rule refuses, that Cloudflare's API never listed.
  EXTRA = auto()
  LATE = auto()


def public_state(
  domain: str,
  node: str,
  records: list[Property],
  listed: list[Listed],
  issuer: str,
  account: str,
) -> tuple[Public, list[Property]]:
  """What public DNS answers for domain, with node where its records are, and
  the records that are EXTRA. listed is all the API has shown, before a change
  too: public DNS can go on answering with what was removed."""

  def passes(name: str) -> bool:
    try:
      check_records(name, node, records, issuer, account)
    except Wrong:
      return False
    return True

  known = {r.says for r in listed}
  wild_ours = _allows_us(records, "issuewild", issuer, account)
  extra = [
    r
    for r in records
    if node == domain
    and r not in known
    and _fate(r, issuer, account, wild_ours) is not Fate.KEEP
  ]
  match passes(domain) and passes(f"*.{domain}"), bool(extra):
    case True, _:
      return Public.RIGHT, []
    case False, True:
      return Public.EXTRA, extra
    case _:
      return Public.LATE, []
