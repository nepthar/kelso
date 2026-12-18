"""Rules block matching requests from the internet; the frontend enforces them.
This module lists, previews, adds and ends them for the admin pages and the API
alike, and reads the frontend's recent requests.
"""

import asyncio
import ipaddress
import json
import re
import secrets
import time
import unicodedata
from typing import Literal

import frontend
import throttle

import apps

MOST_ACTIVE = 200
KEEP_ENDED = 500
LONGEST = 200
MOST_ADDRESSES = 256
# As Live filters. The frontend keeps the last 1000 allowed and the last 1000 denied.
Show = Literal["all", "allowed", "denied"]
LASTS = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "forever": None}
DURATION_LABELS = {
  "1h": "one hour",
  "24h": "24 hours",
  "7d": "7 days",
  "forever": "until ended",
}
CONDITIONS = ("addresses", "hosts", "methods", "path", "path_is", "user_agent")
METHOD = re.compile(r"[A-Z]{1,20}")
HOST = re.compile(r"[a-z0-9.-]{1,253}")
ACTIVE = "ended_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"


class NotFound(LookupError): ...


class Conflict(Exception): ...


WHY_64 = (
  "An IPv6 address is blocked with its whole /64, since one visitor can usually "
  "pick any address in it. To block one address alone, write it with /128."
)


def rfc3339(t: float | None) -> str | None:
  return None if t is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _once(items) -> list[str]:
  return list(dict.fromkeys(items))


def _strings(when: dict, key: str) -> list[str]:
  found = when.get(key) or []
  if not isinstance(found, list) or not all(isinstance(v, str) for v in found):
    raise ValueError(f"{key} is a list of text.")
  return [v.strip() for v in found if v.strip()]


def _text(when: dict, key: str) -> str:
  found = when.get(key) or ""
  if not isinstance(found, str) or len(found) > LONGEST:
    raise ValueError(f"{key} is text of at most {LONGEST} characters.")
  return found


def normalise(when) -> dict:
  if not isinstance(when, dict):
    raise ValueError("when is an object of conditions.")
  if unknown := sorted(set(when) - set(CONDITIONS)):
    raise ValueError(
      f"A rule has no condition {unknown[0]}: use {', '.join(CONDITIONS)}."
    )
  found: dict = {}
  if addresses := _strings(when, "addresses"):
    if len(addresses) > MOST_ADDRESSES:
      raise ValueError(f"A rule holds at most {MOST_ADDRESSES} addresses.")
    nets = []
    for address in addresses:
      try:
        if "%" in address:
          raise ValueError
        key = throttle.address_key(address)
        net = ipaddress.ip_network(key, strict=False)
        mapped = getattr(net.network_address, "ipv4_mapped", None)
        if mapped and net.prefixlen >= 96:
          net = ipaddress.ip_network((mapped, net.prefixlen - 96))
        nets.append(str(net))
      except ValueError:
        raise ValueError(
          f"{address} is not an address or a range such as 203.0.113.0/24."
        ) from None
    found["addresses"] = _once(nets)
  if hosts := _once(h.lower().rstrip(".") for h in _strings(when, "hosts")):
    if bad := next((h for h in hosts if not HOST.fullmatch(h)), None):
      raise ValueError(f"{bad} is not a host name.")
    found["hosts"] = hosts
  if methods := _once(m.upper() for m in _strings(when, "methods")):
    if bad := next((m for m in methods if not METHOD.fullmatch(m)), None):
      raise ValueError(f"{bad} is not a method such as GET or POST.")
    found["methods"] = methods
  path, path_is = _text(when, "path"), _text(when, "path_is")
  if path:
    if not path.startswith("/") or any(
      c.isspace() or unicodedata.category(c) == "Cc" for c in path
    ):
      raise ValueError(
        "A path starts with / and has no spaces or control characters, such as"
        " /wp-login.php."
      )
    if "?" in path:
      raise ValueError("A path has no query (?...): rules do not match the query.")
    # The frontend decodes a path once; what it then means must be what it says.
    if apps.unclear(path):
      raise ValueError(
        f"{path} can be read as more than one path. Write it as an app reads it,"
        " without //, ;, \\, . or .. parts or needless escapes such as %2e, or"
        " block the address instead."
      )
    if path_is not in ("", "prefix", "exact"):
      raise ValueError("path_is is prefix or exact.")
    found |= {"path": path, "path_is": path_is or "prefix"}
  elif path_is:
    raise ValueError("path_is goes with a path.")
  if user_agent := _text(when, "user_agent").strip():
    found["user_agent"] = user_agent
  if not found:
    raise ValueError(
      "A rule needs at least one condition: an address, host, method, path or "
      "user agent."
    )
  return found


def _either(items: list[str]) -> str:
  if len(items) > 3:
    return f"{', '.join(items[:2])} or {len(items) - 2} more"
  return " or ".join([", ".join(items[:-1]), items[-1]] if len(items) > 1 else items)


def summary(when: dict) -> str:
  words = ["Block"]
  methods, path = when.get("methods"), when.get("path")
  words.append(_either(methods) if methods else "requests")
  if methods and not path:
    words.append("requests")
  if path:
    exact = when.get("path_is") == "exact"
    words.append(f"to {path}" if exact else f"to paths starting {path}")
  if hosts := when.get("hosts"):
    words.append("on " + _either(hosts))
  if addresses := when.get("addresses"):
    words.append("from " + _either(addresses))
  if user_agent := when.get("user_agent"):
    words.append(f'with a user agent containing "{user_agent}"')
  return " ".join(words) + ", for visitors from the internet"


def active(store) -> list[dict]:
  rows = store.q(f"SELECT * FROM rules WHERE {ACTIVE} ORDER BY created", time.time())
  return [
    {
      "id": r["id"],
      "when": json.loads(r["when"]),
      "expires_at": rfc3339(r["expires_at"]),
    }
    for r in rows
  ]


def _state(row, now):
  return (
    "ended"
    if row["ended_at"] is not None
    else "expired"
    if row["expires_at"] is not None and row["expires_at"] <= now
    else "active"
  )


def _shown(row, now: float, live: dict) -> dict:
  when = json.loads(row["when"])
  state = _state(row, now)
  here = live.get(row["id"], {}) if state == "active" else {}
  return {
    "id": row["id"],
    "note": row["note"],
    "lasts": row["lasts"],
    "when": when,
    "summary": summary(when),
    "created": rfc3339(row["created"]),
    "created_by": row["created_by"],
    "expires_at": rfc3339(row["expires_at"]),
    "ended_at": rfc3339(row["ended_at"]),
    "ended_by": row["ended_by"],
    "state": state,
    # Whether the frontend has it: until then it blocks nothing.
    "taken": row["id"] in live if state == "active" else None,
    "hits": here.get("hits", 0) if state == "active" else row["previous_hits"],
    "last": here.get("last", row["previous_last"]),
  }


def _live(gw):
  return {r["id"]: r for r in (gw.frontend.status or {}).get("rules") or []}


def listed(gw) -> list[dict]:
  now = time.time()
  live = _live(gw)
  rows = gw.store.q(
    f"SELECT *, {ACTIVE} AS on_now FROM rules"
    " ORDER BY on_now DESC,"
    " CASE WHEN on_now THEN created ELSE coalesce(ended_at, expires_at) END DESC",
    now,
  )
  return [_shown(row, now, live) for row in rows]


def _one(gw, rid: str) -> dict:
  return _shown(_row(gw.store, rid), time.time(), _live(gw))


def _row(store, rid):
  row = store.one("SELECT * FROM rules WHERE id = ?", rid)
  if not row:
    raise NotFound(f"There is no rule {rid}.")
  return row


# `show` is which recent requests to look at, as on Live.
async def preview(gw, when, show: Show = "all") -> dict:
  when = normalise(when)
  has_64 = any(a.endswith("/64") for a in when.get("addresses", ()))
  try:
    found = await asyncio.to_thread(
      gw.frontend.call, "POST", "/rules/preview", {"when": when, "show": show}
    )
  except frontend.Refused as e:
    raise ValueError(str(e)) from e
  return found | {"summary": summary(when), "hint": WHY_64 if has_64 else ""}


# A preview with every request it examined, newest first: each row has the
# conditions of `when` it meets and whether a rule of them would block it.
# The frontend does the matching, so the page and what is blocked cannot
# disagree. No conditions yet is the rows alone.
async def test(gw, when) -> dict:
  when = normalise(when) if when else {}
  try:
    found = await asyncio.to_thread(
      gw.frontend.call, "POST", "/rules/preview", {"when": when, "rows": True}
    )
  except frontend.Refused as e:
    raise ValueError(str(e)) from e
  has_64 = any(a.endswith("/64") for a in when.get("addresses", ()))
  return found | {
    "rows": found.get("rows") or [],
    "summary": summary(when) if when else "",
    "hint": WHY_64 if has_64 else "",
  }


def _editable(store, rid, now):
  row = _row(store, rid)
  if _state(row, now) != "active":
    raise Conflict(f"The rule {rid} is no longer active.")
  return row


def _same_conditions(left, right):
  # Reordering alternatives in a form does not change what the rule matches.
  return left.keys() == right.keys() and all(
    set(v) == set(right[k]) if isinstance(v, list) else v == right[k]
    for k, v in left.items()
  )


def _insert(store, now, by, when, note, lasts, expires, source=None):
  rid = "r-" + secrets.token_hex(4)
  store.q(
    'INSERT INTO rules (id, note, "when", created, created_by, expires_at, lasts, reapplied_from)'
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
    rid,
    note,
    json.dumps(when),
    now,
    by,
    expires,
    lasts,
    source,
  )
  return rid


def _check_limit(store, now):
  if store.one(f"SELECT count(*) FROM rules WHERE {ACTIVE}", now)[0] >= MOST_ACTIVE:
    raise ValueError(f"There are {MOST_ACTIVE} active rules: end one first.")


def _expiry(lasts, now):
  if lasts not in LASTS:
    raise ValueError(f"lasts is {', '.join(LASTS)}.")
  seconds = LASTS[lasts]
  return None if seconds is None else now + seconds


# Returns the rule and, when the frontend did not take it, why.
async def add(
  gw, when, note: str, lasts: str, by: str, *, edit_id: str = ""
) -> tuple[dict, str]:
  store = gw.store
  if edit_id:
    _editable(store, edit_id, time.time())
  when, note = normalise(when), note.strip()
  if len(note) > LONGEST:
    raise ValueError(f"A note is at most {LONGEST} characters.")
  if lasts not in LASTS and not (edit_id and lasts == "keep"):
    raise ValueError(f"lasts is {', '.join(LASTS)}.")
  try:
    seen = await preview(gw, when)
  except frontend.Unreachable as e:
    action = "The rule was not changed" if edit_id else "Nothing was blocked"
    raise RuntimeError(f"{action}: {e}.") from e

  # Another request may have ended the rule during preview. Publish only
  # after the original and its replacement are committed together.
  now = time.time()
  with store._tx():
    current = _editable(store, edit_id, now) if edit_id else None
    if lasts == "keep":
      lasts, expires = current["lasts"], current["expires_at"]
      # The proxy receives whole seconds.
      if expires is not None and expires - now < 1:
        raise Conflict(
          "This rule is expiring. Choose a new duration or reapply it after it expires."
        )
    else:
      expires = _expiry(lasts, now)
    if current and _same_conditions(json.loads(current["when"]), when):
      rid = edit_id
      store.q(
        "UPDATE rules SET note = ?, lasts = ?, expires_at = ? WHERE id = ?",
        note,
        lasts,
        expires,
        rid,
      )
    else:
      if current:
        _mark_ended(gw, edit_id, now, by)
      else:
        _check_limit(store, now)
      rid = _insert(store, now, by, when, note, lasts, expires)
    _prune(store, now)
  problem = await gw.push()
  saved = _one(gw, rid)
  if edit_id and saved["state"] != "active":
    raise Conflict(f"Rule {rid} ended while the change was being sent.")
  return saved | {"preview": seen}, problem


async def reapply(gw, rid: str, by: str) -> tuple[dict, str]:
  store, now = gw.store, time.time()
  # This exact condition set was already validated. No preview or await
  # between checking for a double submission and recording the new rule.
  with store._tx():
    previous = _row(store, rid)
    if _state(previous, now) == "active":
      raise Conflict(f"The rule {rid} is still active.")
    if store.one(
      f"SELECT 1 FROM rules WHERE reapplied_from = ? AND {ACTIVE}", rid, now
    ):
      raise Conflict(f"The rule {rid} has already been reapplied.")
    _check_limit(store, now)
    lasts = previous["lasts"]
    new_id = _insert(
      store,
      now,
      by,
      json.loads(previous["when"]),
      previous["note"],
      lasts,
      _expiry(lasts, now),
      rid,
    )
    _prune(store, now)
  problem = await gw.push()
  return _one(gw, new_id), problem


def _prune(store, now: float) -> None:
  store.q(
    "DELETE FROM rules WHERE id IN (SELECT id FROM rules WHERE NOT"
    f" ({ACTIVE}) ORDER BY coalesce(ended_at, expires_at) DESC LIMIT -1 OFFSET ?)",
    now,
    KEEP_ENDED,
  )


def _mark_ended(gw, rid, now, by):
  last = _live(gw).get(rid, {})
  gw.store.q(
    "UPDATE rules SET ended_at = ?, ended_by = ?, previous_hits = ?, previous_last = ? WHERE id = ?",
    now,
    by,
    last.get("hits"),
    last.get("last"),
    rid,
  )


def settle(gw) -> None:
  """Keep the frontend's final count for a rule that ended or expired.

  The relay reports its last drops for a rule up to five seconds after the rule
  is gone, and the frontend lists a rule for a couple of minutes after it left.
  """
  live = _live(gw)
  if not live:
    return
  rows = gw.store.q(
    "SELECT id, previous_hits FROM rules"
    f" WHERE id IN ({', '.join('?' * len(live))}) AND NOT ({ACTIVE})",
    *live,
    time.time(),
  )
  for row in rows:
    hits, had = live[row["id"]].get("hits"), row["previous_hits"]
    # A rule that expired unused has no count yet, and 0 is its count.
    if hits is not None and (had is None or hits > had):
      gw.store.q(
        "UPDATE rules SET previous_hits = ?, previous_last = ? WHERE id = ?",
        hits,
        live[row["id"]].get("last"),
        row["id"],
      )


async def end(gw, rid: str, by: str) -> tuple[dict, str]:
  found = _one(gw, rid)
  if found["state"] != "active":
    raise Conflict(f"The rule {rid} has already {found['state']}.")
  now = time.time()
  _mark_ended(gw, rid, now, by)
  _prune(gw.store, now)
  problem = await gw.push()
  return _one(gw, rid), problem


def _from(client: str, net) -> bool:
  try:
    return ipaddress.ip_address(client) in net
  except ValueError:
    return False


async def requests(
  gw, cursor: str, host="", address="", blocked=False, limit=1000, show: Show = "all"
) -> dict:
  net = None
  if address:
    try:
      net = ipaddress.ip_network(address.strip(), strict=False)
    except ValueError:
      raise ValueError(f"{address} is not an address or a range.") from None
  found, cursor = await asyncio.to_thread(gw.frontend.recent, cursor, show)
  host = host.strip().lower()
  kept = [
    r
    for r in found["requests"]
    if (not host or r["host"] == host)
    and (not blocked or r.get("rule"))
    and (net is None or _from(r["client"], net))
  ]
  return {"cursor": cursor, "requests": kept[-limit:]}
