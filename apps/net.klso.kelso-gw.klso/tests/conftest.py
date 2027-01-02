import asyncio
import hashlib
import ipaddress
import itertools
import json
import re
import shutil
import sys
import time
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs

import pytest

sys.path.append(str(Path(__file__).resolve().parents[3] / "shared-ui"))
sys.path.insert(0, str(Path(__file__).parent.parent / "gw"))

import db  # noqa: E402
import dns.message  # noqa: E402
import dns.rrset  # noqa: E402
import frontend  # noqa: E402
import lookups  # noqa: E402
from policy import Grant, Level  # noqa: E402
from server import Config, Gateway  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from throttle import Kind  # noqa: E402

ADMIN_PASSWORD = "correct horse battery"
LAN = "10.0.0.9"
LINK_KEY = "test-link-key"
KELSO_COMMIT = "0123456789abcdef" * 2 + "01234567"
MEALIE_SIGN_IN = {
  "kind": "header",
  "header_names": ["X-Forwarded-User", "X-Mealie-Reverse-Proxy-Secret"],
}


def default_kelsod(method, path, payload=None, timeout=5):
  return {
    "headers": {
      "X-Forwarded-User": payload["app_account"],
      "X-Mealie-Reverse-Proxy-Secret": "s3",
    },
    "entry_path": "",
  }


def matches(when: dict, r: dict) -> bool:
  path = when.get("path")
  client = ipaddress.ip_address(r["client"])
  return (
    any(client in ipaddress.ip_network(a) for a in when.get("addresses") or [client])
    and r["host"] in (when.get("hosts") or [r["host"]])
    and r["method"] in (when.get("methods") or [r["method"]])
    and (
      not path
      or r["path"] == path
      or (when["path_is"] == "prefix" and r["path"].startswith(path))
    )
    and when.get("user_agent", "").lower() in r["user_agent"].lower()
  )


# The conditions of `when` that r meets, by name.
def met(when: dict, r: dict) -> list[str]:
  return [
    key
    for key in when
    if key != "path_is" and matches({key: when[key], "path_is": when.get("path_is")}, r)
  ]


def shows(show: str, r: dict) -> bool:
  denied = bool(r.get("refusal")) or r["status"] in (401, 403, 421, 429)
  return show == "all" or denied == (show == "denied")


ACME_DIRECTORY = "https://acme.test/directory"
ACME_ACCOUNT = "https://acme.test/acct/7"
CA = "letsencrypt.org"
GOOD_CAA = f"{CA}; validationmethods=dns-01; accounturi={ACME_ACCOUNT}"


class FakeDNS:
  """Public DNS and the home's own resolver, as lookups asks them."""

  def __init__(self):
    # Issue values by name; a string is why that name's servers do not answer.
    self.caa: dict[str, list[str] | str] = {}
    self.cname: dict[str, str] = {}
    self.web: dict[str, list[str]] = {}
    self.lan: dict[str, list[str]] = {}
    self.asked: list[tuple[str, str]] = []

  async def ask(self, node, kind):
    self.asked.append((node, kind))
    answer = dns.message.make_response(dns.message.make_query(node, kind))
    if node in self.cname:
      kind, records = "CNAME", [self.cname[node]]
    elif kind == "CAA":
      found = self.caa.get(node, [])
      if isinstance(found, str):
        raise lookups.Unread(found)
      records = [f"0 issue {json.dumps(value)}" for value in found]
    else:
      records = [a for a in self.web.get(node, []) if (":" in a) == (kind == "AAAA")]
    if records:
      answer.answer.append(dns.rrset.from_text(f"{node}.", 300, "IN", kind, *records))
    return answer

  async def lan_addresses(self, name):
    self.asked.append((name, "lan"))
    return self.lan.get(name, [])

  def with_(self) -> dict:
    return {"ask": self.ask, "lan": self.lan_addresses, "identity": lambda _: CA}


class FakeCloudflare:
  """The zones, record list and batch of its API, as its docs describe them."""

  def __init__(self, zones=("example.com",)):
    self.zones = zones
    # Zones the token may read and not change.
    self.read_only: tuple[str, ...] = ()
    # By record id: its name and what it says.
    self.records: dict[str, tuple[str, lookups.Property]] = {}
    self.refuses: tuple[int, int, str] | None = None
    self.addresses: dict[str, dict] = {}
    self.ssl = {z: True for z in zones}
    self.batches: list[dict] = []
    self._ids = itertools.count(1)

  def put(self, name, value, tag="issue", flags=0) -> str:
    record = f"r{next(self._ids)}"
    self.records[record] = (name, lookups.Property(flags, tag, value))
    return record

  def says(self) -> list[str]:
    return sorted(f"{name} {says}" for name, says in self.records.values())

  def transport(self, method, path, token, body):
    body = body or {}
    # Stricter than its docs, which make type and name optional in a patch.
    refuses = self.refuses
    for new in body.get("patches", []) + body.get("posts", []):
      if new.get("type") in ("A", "AAAA"):
        assert (
          new["content"] and new["proxied"] is False and new["name"].startswith("*.")
        )
        continue
      if new.get("type") != "CAA" or not new.get("name") or not new.get("data"):
        refuses = (400, 9000, "A record lacks its type, name or data")
    if refuses:
      status, code, message = refuses
      errors = [{"code": code, "message": message}]
      return status, json.dumps({"success": False, "errors": errors, "result": None})
    where, _, query = path.partition("?")
    asked = {key: found for key, [found] in parse_qs(query).items()}
    match method, where.strip("/").split("/"):
      case "GET", ["zones"]:
        result = [
          # Ids in the other order from names, as Cloudflare's are in none.
          {
            "id": f"{9 - i}-{z}",
            "name": z,
            "permissions": ["#zone:read", "#dns_records:read"]
            + ["#dns_records:edit"] * (z not in self.read_only),
          }
          for i, z in enumerate(self.zones)
          if asked.get("name", z.lower()) == z.lower()
        ]
      case "GET" | "PATCH", ["zones", zone, "ssl", "universal", "settings"]:
        if token == "dns-only" or (token == "ssl-read" and method == "PATCH"):
          return 403, '{"success": false}'
        name = zone.split("-", 1)[1]
        if method == "PATCH":
          assert body == {"enabled": False}
          self.ssl[name] = False
        result = {"enabled": self.ssl.get(name, True)}
      case "GET", ["zones", _, "dns_records"]:
        result = [
          {"id": record, "type": "CAA", "name": name, "data": says._asdict()}
          for record, (name, says) in self.records.items()
          if name == asked["name"] and asked.get("type", "CAA") == "CAA"
        ]
        result += [
          dict(r, id=key)
          for key, r in self.addresses.items()
          if r["name"] == asked["name"] and "type" not in asked
        ]
      case "POST", ["zones", _, "dns_records", "batch"]:
        self.batches.append(body)
        for gone in body.get("deletes", []):
          if gone["id"] in self.addresses:
            del self.addresses[gone["id"]]
          else:
            del self.records[gone["id"]]
        for new in body.get("patches", []):
          name, _ = self.records[new["id"]]
          self.records[new["id"]] = (name, lookups.Property(**new["data"]))
        for new in body.get("posts", []):
          if new["type"] == "CAA":
            self.put(new["name"], **new["data"])
          else:
            self.addresses[f"r{next(self._ids)}"] = new
        result = {}
    return 200, json.dumps({"success": True, "errors": [], "result": result})


def set_up_domain(
  admin, zone: str, prefix: str = "", token: str = "", relay: bool = False
):
  """Both steps of Add domain, confirmed: its last answer."""
  step = admin.post("/admin/domains/token", data={"token": token or DNS_TOKEN})
  if step.status_code != 303:
    return step
  page, chosen = (
    step.headers["location"],
    {"zone": zone, "prefix": prefix, "relay": str(relay)},
  )
  shown = admin.get(page, params=chosen | {"check": "true"})
  digest = re.search(r'name="plan" value="([0-9a-f]+)"', shown.text)
  if not digest:
    return shown
  return admin.post(page, data=chosen | {"plan": digest.group(1)})


def look(gw) -> None:
  """Reads the frontend's status and asks DNS afresh, as the gateway's loops
  would in time."""
  asyncio.run(gw.sync_frontend())
  asyncio.run(gw.look_up(afresh=True))


class FakeFrontend:
  """The frontend's control API, as the contract describes it."""

  def __init__(self):
    self.instance = "first"
    self.config: dict | None = None
    self.refusal = ""
    self.config_refusal = ""
    self.down = False
    self.certificates: list[dict] = []
    self.acme_account = ""
    self.self_signed = False
    self.relay: dict | None = None
    # What /status says of each rule: hits and last.
    self.rules: list[dict] = []
    self.requests: list[dict] = []
    self.host_bytes: dict[str, int] = {}
    # Counts not yet acknowledged; the first `sent` went out in `batch`.
    self.logins: list[dict] = []
    self.rows: list[dict] = []
    self.batch, self.sent, self.batches = "", 0, 0
    # What counted toward each app's lockdown since the last drain.
    self.denied: dict[str, int] = {}
    # Loses the next ack of a batch that holds rows.
    self.lose_ack = False
    self.calls: list[tuple[str, str]] = []

  def restart(self) -> None:
    self.instance, self.config, self.rows, self.sent = "second", None, [], 0

  def __call__(self, method, path, payload):
    if self.down:
      raise ConnectionRefusedError(111, "Connection refused")
    self.calls.append((method, path))
    if (method, path) == ("PUT", "/config"):
      if self.refusal or self.config_refusal:
        return 400, {"error": self.refusal or self.config_refusal}
      self.config = payload
      return 200, {"revision": payload["revision"]}
    if (method, path) == ("GET", "/status"):
      return 200, {
        "instance": self.instance,
        "revision": self.config and self.config["revision"],
        "started_at": "2026-12-15T10:00:00Z",
        "acme_account": self.acme_account,
        "certificates": self.certificates,
        "acme_directory": "" if self.self_signed else ACME_DIRECTORY,
        "self_signed": self.self_signed,
        "relay": self.relay,
        "blocked": sum(r.get("hits") or 0 for r in self.rules),
        "rules": self.rules
        or [
          {"id": r["id"], "hits": 0, "last": None}
          for r in (self.config or {}).get("rules", [])
        ],
      }
    if (method, path) == ("POST", "/certificates/retry"):
      return 200, {}
    if (method, path) == ("POST", "/rules/preview"):
      if self.refusal:
        return 400, {"error": self.refusal}
      when, rows = payload["when"], payload.get("rows")
      if not when and not rows:
        return 400, {"error": "a rule needs at least one condition"}
      seen = [
        r
        for r in self.requests
        if r["blockable"] and shows(payload.get("show", "all"), r)
      ][-(rows or 1000) :]
      hit = [r for r in seen if when and matches(when, r)]
      found = {
        "examined": len(seen),
        "oldest": seen[0]["time"] if seen else None,
        "matched": len(hit),
        "answered": sum(r["status"] < 400 for r in hit),
        "addresses": len({r["client"] for r in hit}),
        "hosts": dict(Counter(r["host"] for r in hit)),
        "sample": hit[::-1][:20],
      }
      if rows:
        assert type(rows) is int and 0 < rows <= 1000
        found["rows"] = [
          r | {"met": met(when, r), "match": r in hit} for r in seen[::-1]
        ]
      return 200, found
    if (method, path) == ("POST", "/drain"):
      acked = payload["ack"] == self.batch and self.sent
      if acked and self.lose_ack:
        self.lose_ack = False
      elif acked:
        del self.rows[: self.sent]
        self.logins.clear()
      self.batches += 1
      self.batch, self.sent = f"batch-{self.batches}", len(self.rows)
      denied, self.denied = self.denied, {}
      return 200, {
        "batch": self.batch,
        "rows": list(self.rows),
        "denied": denied,
        "logins": list(self.logins),
      }
    if method == "GET" and path.startswith("/recent"):
      query = parse_qs(path.partition("?")[2])
      show = query["show"][0]
      found = [r for r in self.requests if shows(show, r)]
      if "limit" in query:
        found = found[-int(query["limit"][0]) :]
      return 200, {
        "instance": self.instance,
        "requests": found,
        "sent": dict(self.host_bytes),
        "elapsed_ms": int(time.monotonic() * 1000),
      }
    return 404, {"error": "not found"}


DNS_TOKEN = "test-dns-token"


@pytest.fixture
def fake_frontend():
  return FakeFrontend()


@pytest.fixture
def fake_dns():
  return FakeDNS()


@pytest.fixture
def fake_cloudflare():
  return FakeCloudflare()


@pytest.fixture(scope="session")
def _migrated_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
  path = tmp_path_factory.mktemp("gw-schema") / "gateway.db"
  db.migrate(path)
  return path


@pytest.fixture(autouse=True)
def _fast_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(
    db,
    "_scrypt",
    lambda value, salt: hashlib.scrypt(value.encode(), salt=salt, n=2**8, r=8, p=1),
  )


@pytest.fixture
def gateway(tmp_path, _migrated_db, fake_frontend, fake_dns, fake_cloudflare):
  cfg = Config(
    data_dir=tmp_path,
    api_token="test-api-token",
    admin_password=ADMIN_PASSWORD,
    totp_key="test-totp-key",
    link_key=LINK_KEY,
    kelso_source="https://github.com/nepthar/kelso",
    kelso_commit=KELSO_COMMIT,
  )
  shutil.copyfile(_migrated_db, cfg.db_path)
  gw = Gateway(
    cfg,
    kelsod_transport=default_kelsod,
    frontend_transport=fake_frontend,
    lookups_with=fake_dns.with_(),
    cloudflare_transport=fake_cloudflare.transport,
  )
  gw.store.put_domain("example.com", DNS_TOKEN)
  gw.store.set_host_token(cfg.api_token)
  gw.store.set_setting("internet_off", "")
  gw.throttle.limits = dict.fromkeys(Kind, 3)
  # A random salt would put two of a test's visitors in one bin now and then.
  gw.throttle.salt = b"test"
  yield gw
  gw.close()


def add_account(store, username, name, password) -> int:
  aid = store.add_domain_account(username, name)
  asyncio.run(store.set_password(aid, password))
  return aid


def _set_grant(policy, g: Grant | None, app, host, account, scope):
  """Puts `g` in place of the visitor's grant for the host and scope, if any.
  None removes it."""
  old = policy.store.grant_like(app, host, account, scope)
  match old, g:
    case None, None:
      pass
    case None, _:
      policy.create(g)
    case _, None:
      policy.delete(old["id"])
    case _:
      policy.update(old["id"], g)


def grant_account(policy, app, host, account, app_account=None, *, scope="any"):
  level = Level.PASS if app_account is None else Level.USER
  g = Grant(app, host, account, db.Scope(scope), level, app_account)
  _set_grant(policy, g, app, host, account, scope)


def revoke_account(policy, app, host, account, *, scope="any"):
  _set_grant(policy, None, app, host, account, scope)


def set_network(policy, app, host, *, scope, grant):
  """Anyone's grant. None removes it."""
  g = grant and Grant(app, host, None, db.Scope(scope), Level(grant))
  _set_grant(policy, g, app, host, None, scope)


def anyone_grants(store, app, host) -> dict[str, str]:
  """Anyone's levels on the host, by scope."""
  return {
    g["scope"]: g["level"]
    for g in store.grants()
    if not g["all_accounts"]
    and (g["app"], g["host"], g["account"]) == (app, host, None)
  }


def grants_of(store, aid):
  return store.q(
    "SELECT * FROM grants WHERE account = ? ORDER BY host, app, scope", aid
  )


def grant_body(host, account=None, scope="lan", level="pass", app="net.klso.mealie"):
  """A grant as /api/grants takes it. No account is Anyone."""
  return {"app": app, "host": host, "account": account, "scope": scope, "level": level}


def in_words(answer: dict) -> str:
  """What a change would do, flattened to one line to search."""

  def reached(r):
    return r["text"] + (f" ({r['why']})" if r["why"] else "")

  if "error" in answer:
    return answer["error"]
  said = []
  for p in answer["previews"]:
    said.append(p["note"])
    for s in p["sections"]:
      waits = " and ".join(s["waits"])
      said.append(s["network"] + (f" once {waits}" if waits else ""))
      for shift in s["shifts"]:
        change = reached(shift["after"])
        if shift["before"]:
          change = f"{reached(shift['before'])} → {change}"
        said.append(f"{shift['what']}: {', '.join(shift['names'])} {change}")
      if s["exposes"]:
        said += [f"exposes {s['exposes']}", *s["paths"]]
      said.append(f"Who can connect then: {s['who']}")
  if not answer["previews"]:
    said.append(answer["nothing"])
  return " ".join(part for part in said if part)


def grant_test(admin, op, gid=None, **body) -> str:
  given = {key: value for key, value in body.items() if value is not None}
  asked = {"op": op} | ({} if gid is None else {"id": gid}) | given
  return in_words(admin.get("/admin/grants/test", params=asked).json())


def redeclare(store, host, sign_in):
  """The app registers the same route again with another [sign_in]."""
  row = store.route(host)
  same = (row[k] for k in ("host", "app", "domain", "address", "port", "scheme"))
  store.put_route(*same, sign_in, row["made_by"])


def add_mealie(gw: Gateway, auth: bool = True, sign_in=None):
  gw.store.put_route(
    "mealie.example.com",
    "net.klso.mealie",
    "example.com",
    "127.0.0.1",
    41003,
    "http",
    MEALIE_SIGN_IN if sign_in is None else sign_in,
    "kelso",
  )
  if not auth:
    set_network(
      gw.policy, "net.klso.mealie", "mealie.example.com", scope="lan", grant="pass"
    )


def add_wiki(gw: Gateway, auth: bool = True):
  gw.store.put_route(
    "wiki.example.com",
    "net.klso.wiki",
    "example.com",
    "10.0.0.5",
    41004,
    "http",
    None,
    "kelso",
  )
  if not auth:
    set_network(
      gw.policy, "net.klso.wiki", "wiki.example.com", scope="lan", grant="pass"
    )


def assert_our_cookie(response, name: str) -> None:
  [cookie] = [c for c in response.headers.get_list("set-cookie") if c.startswith(name)]
  flags = {flag.strip().lower() for flag in cookie.split(";")[1:]}
  assert {"secure", "httponly", "samesite=lax", "path=/"} <= flags
  assert not any(flag.startswith("domain") for flag in flags)


# What the frontend's admin listener adds; the admin service answers nothing
# without it.
def by_admin_port(gw: Gateway) -> dict:
  return {frontend.ADMIN_HEADER: gw.config.link_key}


# What the frontend says of a visitor at `address`: these tests put the
# internet in 203.0.113.0/24 and the LAN anywhere else.
def sent_from(address: str) -> dict:
  origin = "internet" if address.startswith("203.0.113.") else "lan"
  return {"x-forwarded-for": address, frontend.ORIGIN_HEADER: origin}


def new_visitor(gw: Gateway) -> TestClient:
  return TestClient(gw.visitor, follow_redirects=False, headers=sent_from(LAN))


@pytest.fixture
def visitor(gateway):
  with new_visitor(gateway) as client:
    yield client


@pytest.fixture
def admin(gateway):
  with TestClient(
    gateway.admin,
    base_url="https://gw.test",
    follow_redirects=False,
    headers={"origin": "https://gw.test"} | by_admin_port(gateway),
  ) as client:
    signed = client.post("/admin/sign-in", data={"password": ADMIN_PASSWORD})
    assert signed.status_code == 303
    yield client


@pytest.fixture
def api(gateway):
  with TestClient(
    gateway.admin,
    base_url="https://gw.test",
    follow_redirects=False,
    headers={"authorization": "Bearer test-api-token"} | by_admin_port(gateway),
  ) as client:
    yield client
