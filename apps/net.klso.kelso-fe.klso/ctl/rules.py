"""Rules as the operator sees them: built from the rule builder's form, read as a sentence, and how long each has left.

A rule is kelso-fe's rule JSON exactly; kelso-fe checks it, so nothing here
repeats its validation beyond what the form needs to say clearly.
"""

import ipaddress
import secrets
from datetime import UTC, datetime, timedelta

ACTIONS = {
  "drop": "drop",
  "close": "close",
  "auth": "require sign-in for",
  "allow": "allow",
}
MODES = ("log_only", "enforce")
EXPIRY = {"1h": timedelta(hours=1), "24h": timedelta(hours=24), "permanent": None}
# The builder's fields: (name, what it says, the ops it offers, first one the default).
FIELDS = (
  ("ip", "Address", ("exact", "net")),
  ("host", "Host", ("eq",)),
  ("method", "Method", ("eq",)),
  ("path", "Path", ("eq", "prefix")),
  ("query", "Query", ("eq", "missing")),
  ("ua", "User-Agent", ("eq", "contains", "missing")),
  ("lang", "Accept-Language", ("missing", "eq")),
  ("referer", "Referer", ("eq", "missing")),
)
HEADERS = {"ua": "User-Agent", "lang": "Accept-Language", "referer": "Referer"}
OP_WORDS = {
  "eq": "is",
  "prefix": "starts with",
  "contains": "contains",
  "missing": "missing",
}
NOTE_MAX = 200


def new_id(taken) -> str:
  while (rule_id := f"r-{secrets.token_hex(2)}") in taken:
    pass
  return rule_id


def network(ip: str) -> str:
  """The /24 of an IPv4 address, the /48 of an IPv6 one, or the CIDR itself if given one."""
  if "/" in ip:
    return str(ipaddress.ip_network(ip, strict=False))
  address = ipaddress.ip_address(ip)
  bits = 24 if address.version == 4 else 48
  return str(ipaddress.ip_network(f"{address}/{bits}", strict=False))


def form_from(entry: dict | None, your_ip: str) -> tuple[dict, set]:
  """The builder's form for a recorded request, and the fields ticked to start with.

  Address and path only: a rule on host or User-Agent alone can catch everyone.
  The address stays unticked when it is the admin's own.
  """
  e = entry or {}
  form = {
    "ip": e.get("ip", ""),
    "ip_op": "exact",
    "host": e.get("host", ""),
    "method": e.get("method", ""),
    "path": e.get("path", ""),
    "path_op": "eq",
    "query": e.get("query", ""),
    "query_op": "eq" if e.get("query") or not entry else "missing",
    "ua": e.get("user_agent", ""),
    "ua_op": "eq" if e.get("user_agent") or not entry else "missing",
    "lang": e.get("accept_language", ""),
    "lang_op": "eq" if e.get("accept_language") else "missing",
    "referer": e.get("referer", ""),
    "referer_op": "eq" if e.get("referer") or not entry else "missing",
    "action": "drop",
    "mode": "log_only",
    "expiry": "1h",
    "note": "",
  }
  ticked = set()
  if entry:
    ticked = {"path"} | ({"ip"} if e.get("ip") != your_ip else set())
  return form, ticked


def _predicate(field: str, op: str, value: str) -> dict:
  value = value.strip() if field in ("ip", "host", "method") else value
  if field == "ip":
    try:
      if op == "net":
        return {"field": "ip", "op": "in", "values": [network(value)]}
      if "/" in value:
        return {
          "field": "ip",
          "op": "eq",
          "value": str(ipaddress.ip_network(value, strict=False)),
        }
      return {"field": "ip", "op": "eq", "value": str(ipaddress.ip_address(value))}
    except ValueError:
      raise ValueError(f"{value!r} is not an IP address or CIDR.") from None
  where = (
    {"field": "header", "name": HEADERS[field]}
    if field in HEADERS
    else {"field": field}
  )
  if op == "missing":
    return where | {"op": "missing"}
  if not value:
    label = next(label for name, label, _ in FIELDS if name == field)
    raise ValueError(f"{label} is ticked but empty. Fill it in or untick it.")
  return where | {"op": op, "value": value}


def build(form, rule_id: str, now: datetime) -> dict:
  """kelso-fe's rule JSON from the builder's form. Raises ValueError for the admin to read."""
  ticked = set(form.getlist("on"))
  when = []
  for field, _, ops in FIELDS:
    if field in ticked:
      op = form.get(f"{field}_op", ops[0])
      if op not in ops:
        raise ValueError(f"{op!r} is not a way to match {field}.")
      when.append(_predicate(field, op, form.get(field, "")))
  if not when:
    raise ValueError(
      "Tick at least one field: a rule with none would match everything."
    )
  action, mode = form.get("action", ""), form.get("mode", "")
  if action not in ACTIONS or mode not in MODES:
    raise ValueError("Pick an action and a mode.")
  if form.get("expiry", "") not in EXPIRY:
    raise ValueError("Pick how long the rule lasts.")
  note = form.get("note", "").strip()
  if len(note) > NOTE_MAX:
    raise ValueError(f"A note is at most {NOTE_MAX} characters.")
  rule = {"id": rule_id, "mode": mode, "action": action}
  if note:
    rule["note"] = note
  if lasts := EXPIRY[form["expiry"]]:
    rule["expires_at"] = (now + lasts).strftime("%Y-%m-%dT%H:%M:%SZ")
  return rule | {"when": when}


def _phrase(p: dict) -> str:
  name = p["name"] if p["field"] == "header" else p["field"]
  op = OP_WORDS.get(p["op"], p["op"])
  if p["op"] == "present":
    text = f"with a {name}"
  elif p["op"] == "missing":
    text = f"with no {name}"
  elif p["op"] == "in":
    text = f"with {name} in {', '.join(p['values'])}"
  else:
    text = f'with {name} {op} "{p["value"]}"'
  return text.replace("with ", "without ", 1) if p.get("negate") else text


def summary(rule: dict) -> str:
  """The rule as a sentence: drop POST /wp-login.php* from 203.0.113.0/24."""
  method = target = host = source = ""
  rest = []
  for p in rule["when"]:
    plain = not p.get("negate")
    if plain and p["field"] == "method" and p["op"] == "eq":
      method = p["value"].upper()
    elif plain and p["field"] == "path" and p["op"] in ("eq", "prefix"):
      target = p["value"] + ("*" if p["op"] == "prefix" else "")
    elif plain and p["field"] == "host" and p["op"] == "eq":
      host = f"on {p['value']}"
    elif plain and p["field"] == "ip":
      source = "from " + ", ".join(p.get("values") or [p.get("value", "")])
    else:
      rest.append(_phrase(p))
  if not target:
    target = "requests"
  words = [ACTIONS.get(rule["action"], rule["action"]), method, target, host, source]
  return " ".join(w for w in words + rest if w)


def expiry(rule: dict, now: datetime) -> tuple[str, bool]:
  """How long the rule has left in words, and whether it has run out."""
  at = rule.get("expires_at")
  if not at:
    return "permanent", False
  left = (datetime.fromisoformat(at) - now).total_seconds()
  if left <= 0:
    return "expired", True
  for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
    if left >= size:
      n = int(left // size)
      return f"in {n} {unit}{'s' if n > 1 else ''}", False
  return "in under a minute", False


def utcnow() -> datetime:
  return datetime.now(UTC)
