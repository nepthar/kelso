"""What DNS says of the gateway's names. The frontend looks nothing up: it is
told which names the relay may carry, and this module decides that.

A name goes to the relay only while its CAA records stop anyone who controls
the relay from getting a certificate for it: every CA allowed to issue must be
limited to dns-01 validation and to the gateway's own ACME account. The rest is
for the operator to read on Settings: where each domain's names point for the
internet, and for this container's own resolver.
"""

import asyncio
import json
import socket
import time
import urllib.request

import dns.asyncquery
import dns.exception
import dns.message
import dns.name
import dns.rcode
import dns.rdatatype

# A home's own resolver may answer differently from the one a CA uses.
PUBLIC = ("1.1.1.1", "8.8.8.8", "9.9.9.9")
SERVER_SECONDS = 3
# One question, all its servers and the climb to the zone's records included.
ANSWER_SECONDS = 10
LAN_SECONDS = 3
SETTLED_SECONDS = 3600
UNSETTLED_SECONDS = 60
# Looked up for a domain with no name of its own to ask about: only a
# wildcard record answers for it.
PROBE = "kelso-gw-check"
NO_ACCOUNT = (
  "the gateway's ACME account is not known yet, so its CAA record cannot be "
  "checked; it is known once a certificate has been issued"
)


class Unread(Exception):
  """The records could not be read, which says nothing of what they hold."""


class Wrong(Exception):
  """Names the zone-file record to add, change or remove."""


async def ask_public(
  node: str, kind: str, servers=PUBLIC, port=53
) -> dns.message.Message:
  query = dns.message.make_query(node, kind, use_edns=0, payload=1232)
  problems = []
  for server in servers:
    try:
      answer, _ = await dns.asyncquery.udp_with_fallback(
        query, server, timeout=SERVER_SECONDS, port=port
      )
    except (dns.exception.DNSException, OSError) as e:
      problems.append(f"{server}: {e or type(e).__name__}")
      continue
    if answer.rcode() in (dns.rcode.NOERROR, dns.rcode.NXDOMAIN):
      return answer
    problems.append(f"{server} answered {dns.rcode.to_text(answer.rcode())}")
  raise Unread("; ".join(problems))


async def lan_addresses(name: str) -> list[str]:
  loop = asyncio.get_running_loop()
  try:
    found = await loop.getaddrinfo(name, None, type=socket.SOCK_STREAM)
  except socket.gaierror as e:
    if e.errno in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", None)):
      return []
    raise Unread(e.strerror or str(e)) from e
  return [info[4][0] for info in found]


def caa_identity(directory: str) -> str:
  """The name CAA records use for the CA, from its ACME directory."""
  with urllib.request.urlopen(directory, timeout=ANSWER_SECONDS) as response:
    meta = json.loads(response.read(1 << 20)).get("meta") or {}
  identities = meta.get("caaIdentities") or [""]
  return identities[0].strip()


# A dangling alias can be present even in an NXDOMAIN answer.
def _alias(node: str, answer: dns.message.Message) -> str:
  for rrset in answer.answer:
    if rrset.rdtype in (dns.rdatatype.CNAME, dns.rdatatype.DNAME):
      relation = (
        "a CNAME to" if rrset.rdtype == dns.rdatatype.CNAME else "under a DNAME to"
      )
      target = rrset[0].target.to_text(omit_final_dot=True)
      return (
        f"{node} is {relation} {target}, so whoever controls {target} can override "
        "its CAA records; use an A or AAAA record instead"
      )
  return ""


def _quoted(value: str) -> str:
  return json.dumps(value)


def _record(node: str, tag: str, value: str) -> str:
  return f"{node}. CAA 0 {tag} {_quoted(value)}"


def caa_value(issuer: str, account: str) -> str:
  return f"{issuer}; validationmethods=dns-01; accounturi={account}"


def record(node: str, issuer: str, account: str) -> str:
  """The zone-file record that lets only issuer issue for node and the names
  under it, by dns-01, to account."""
  return _record(node, "issue", caa_value(issuer, account))


# RFC 8659 section 4.2: issuer-domain-name [; key=value]...
def _issue_value(value: str) -> tuple[str, dict[str, str]]:
  domain, *rest = value.split(";")
  domain = domain.strip().lower()
  params = {}
  for part in rest:
    part = part.strip()
    if not part:
      continue
    key, eq, val = part.partition("=")
    if not eq or not key or " " in key or "\t" in key:
      raise ValueError(f"malformed parameter {_quoted(part)}")
    # A CA may match tags case-sensitively or keep the first of two values,
    # so either would leave the record not limiting anything.
    if key != key.lower():
      raise ValueError(f"parameter {_quoted(key)} must be lowercase")
    if key in params:
      raise ValueError(f"parameter {_quoted(key)} appears twice")
    params[key] = val.strip()
  if not domain and params:
    raise ValueError("parameters without an issuer")
  return domain, params


def _only_dns01(methods: str) -> bool:
  return bool(methods) and all(m == "dns-01" for m in methods.split(","))


def _check_tag(
  name: str,
  node: str,
  issuer: str,
  account: str,
  tag: str,
  values: list[str],
  must_allow: bool,
) -> None:
  ours = _record(node, tag, caa_value(issuer, account))
  if not values:
    raise Wrong(
      f"CAA at {node} has no {_quoted(tag)} property, so any CA may issue for "
      f"{name} with any validation method; add {ours}"
    )
  allowed = False
  for value in values:
    here = _record(node, tag, value)
    try:
      domain, params = _issue_value(value)
    except ValueError as e:
      raise Wrong(
        f"CAA at {node}: cannot read {here}: {e}; replace it with {ours}"
      ) from e
    if not domain:
      continue
    if domain != issuer:
      raise Wrong(
        f"CAA at {node} lets {domain} issue for {name}, and only {issuer} is "
        f"trusted to enforce validationmethods and accounturi; remove {here}"
      )
    if not _only_dns01(params.get("validationmethods", "")):
      raise Wrong(
        f"CAA at {node} lets {domain} issue for {name} without dns-01, so whoever "
        f"runs the relay could pass its challenge; change {here} to {ours}"
      )
    if params.get("accounturi") != account:
      raise Wrong(
        f"CAA at {node} lets {domain} issue for {name} to an account other than "
        f"{account}; change {here} to {ours}"
      )
    allowed = True
  if must_allow and not allowed:
    raise Wrong(
      f"CAA at {node} does not let {issuer} issue for {name}, so certificates "
      f"can't be renewed; add {ours}"
    )


async def check_caa(ask, name: str, issuer: str, account: str) -> None:
  """RFC 8659's climb from name to the first CAA records. issuer is the CA the
  gateway uses and the only one allowed to issue, since a CA that ignores
  validationmethods and accounturi would issue anyway. Raises Wrong or Unread."""
  base = name.lower().rstrip(".")
  wildcard = base.startswith("*.")
  base = base.removeprefix("*.")
  issuer = issuer.lower()
  node = base
  while True:
    try:
      answer = await ask(node, "CAA")
    except Unread as e:
      raise Unread(f"CAA lookup for {node} failed, so {name} is refused: {e}") from e
    if alias := _alias(node, answer):
      raise Wrong(f"CAA lookup for {node} failed, so {name} is refused: {alias}")
    records = [
      rdata
      for rrset in answer.answer
      if rrset.rdtype == dns.rdatatype.CAA
      and answer.rcode() == dns.rcode.NOERROR
      and rrset.name == dns.name.from_text(node)
      for rdata in rrset
    ]
    if records:
      break
    _, dot, node = node.partition(".")
    if not dot:
      raise Wrong(
        f"{name} has no CAA record, so any CA may issue for it with any "
        f"validation method; add {record(base, issuer, account)}"
      )
  issue, issuewild = [], []
  for rdata in records:
    tag = rdata.tag.decode(errors="replace").lower()
    if tag == "issue":
      issue.append(rdata.value.decode(errors="replace"))
    elif tag == "issuewild":
      issuewild.append(rdata.value.decode(errors="replace"))
    elif rdata.flags & 128 and tag != "iodef":
      raise Wrong(
        f"CAA at {node} has the unknown critical property {_quoted(tag)}, which "
        f"stops every CA including {issuer}; remove it"
      )
  _check_tag(name, node, issuer, account, "issue", issue, not wildcard or not issuewild)
  if wildcard and issuewild:
    _check_tag(name, node, issuer, account, "issuewild", issuewild, True)


async def public_addresses(ask, name: str) -> list[str]:
  """Where name points for the internet, through any alias."""
  found, problems = [], []
  for kind in ("A", "AAAA"):
    try:
      answer = await ask(name, kind)
    except Unread as e:
      problems.append(str(e))
      continue
    if answer.rcode() == dns.rcode.NXDOMAIN:
      break
    found += [
      rdata.address
      for rrset in answer.answer
      if rrset.rdtype == dns.rdatatype.from_text(kind)
      for rdata in rrset
    ]
  if not found and problems:
    raise Unread("; ".join(problems))
  return found


def probe(domain: str, hosts: list[str], domain_of) -> str:
  """The name looked up to see where domain's names point: one it serves, or
  else one only a wildcard record answers for."""
  return min((h for h in hosts if domain_of(h) == domain), default=f"{PROBE}.{domain}")


class Lookups:
  """Answers are kept by question. A question names all it depends on, so a
  new ACME account asks again without anything being cleared."""

  def __init__(self, ask=ask_public, lan=lan_addresses, identity=caa_identity):
    self._ask, self._lan, self._identity = ask, lan, identity
    self._found: dict[tuple, dict] = {}
    self._due: dict[tuple, float] = {}

  def _ca(self, status: dict) -> tuple[str, str, str]:
    """The CA's CAA name and the gateway's account with it, or why not. With
    no name and no problem, the CA's name is not looked up yet."""
    account, directory = status.get("acme_account"), status.get("acme_directory")
    if not account or not directory:
      return "", "", NO_ACCOUNT
    issuer = self._found.get(("issuer", directory), {})
    return issuer.get("name", ""), account, issuer.get("problem", "")

  def caa(self, status: dict, name: str) -> dict:
    """state is ok; wrong, with the record to change in problem; unknown when
    it could not be read; or empty when not looked up yet."""
    if status.get("self_signed"):
      # No CA for a record to name.
      return {"state": "ok", "problem": ""}
    issuer, account, problem = self._ca(status)
    if problem:
      return {"state": "unknown", "problem": problem}
    return self._found.get(("caa", name, issuer, account), {"state": "", "problem": ""})

  def questions(
    self, status: dict, domains: dict[str, str], offered: list[str], relay: bool
  ) -> list[tuple]:
    """domains maps each to its probe name. Only a relay needs CAA records."""
    asked = [
      (kind, name) for name in sorted(set(domains.values())) for kind in ("web", "lan")
    ]
    directory = status.get("acme_directory")
    if not relay or status.get("self_signed") or not directory:
      return asked
    asked.append(("issuer", directory))
    issuer, account, problem = self._ca(status)
    if issuer:
      asked += [("caa", name, issuer, account) for name in sorted({*domains, *offered})]
    return asked

  async def _answer(self, question: tuple) -> dict:
    kind, name = question[:2]
    try:
      async with asyncio.timeout(LAN_SECONDS if kind == "lan" else ANSWER_SECONDS):
        if kind == "issuer":
          found = await asyncio.to_thread(self._identity, name)
          if not found:
            raise Wrong(
              f"the ACME directory {name} names no CAA identity, so the gateway "
              "cannot check CAA records for it; use a CA whose directory does"
            )
          return {"name": found, "problem": ""}
        if kind == "caa":
          await check_caa(self._ask, *question[1:])
          return {"state": "ok", "problem": ""}
        found = await (
          self._lan(name) if kind == "lan" else public_addresses(self._ask, name)
        )
        return {"name": name, "addresses": sorted(set(found)), "error": ""}
    except (Unread, Wrong, TimeoutError, OSError, ValueError) as e:
      why = str(e) or "no answer in time"
      if kind == "issuer":
        return {
          "problem": f"cannot read the CA's CAA name from its ACME directory {name}: {why}"
        }
      if kind == "caa":
        match e:
          case Wrong():
            return {"state": "wrong", "problem": why}
          case _:
            return {"state": "unknown", "problem": why}
      return {"name": name, "addresses": [], "error": why}

  async def look(self, questions: list[tuple], now: float | None = None) -> None:
    """Asks what is due: each minute until an answer is one nobody has to act
    on, each hour after."""
    now = time.time() if now is None else now
    for kept in (self._found, self._due):
      for gone in set(kept) - set(questions):
        del kept[gone]
    due = [q for q in questions if now >= self._due.get(q, 0)]
    for question, found in zip(
      due, await asyncio.gather(*map(self._answer, due)), strict=True
    ):
      self._found[question] = found
      settled = not (found.get("problem") or found.get("error"))
      self._due[question] = now + (SETTLED_SECONDS if settled else UNSETTLED_SECONDS)

  def expire(self) -> None:
    """Makes every question due; the answers stay until they are asked again."""
    self._due.clear()

  def domain(self, status: dict, name: str, probe: str, relay: bool) -> dict:
    """What Settings shows for one domain."""
    caa = self.caa(status, name) if relay else {"state": "", "problem": ""}
    issuer, account, problem = self._ca(status)
    blank = {"name": "", "addresses": [], "error": ""}
    return {
      "caa": caa["state"],
      "caa_problem": caa["problem"],
      "caa_value": caa_value(issuer, account) if issuer else "",
      "caa_record": record(name, issuer, account) if issuer else "",
      "web_dns": self._found.get(("web", probe), blank),
      "lan_dns": self._found.get(("lan", probe), blank),
    }
