"""Domain accounts johnny and maria (grandpa deactivated) and the admin share the
password "preview-password". `?as=johnny` or `?as=nobody` on the visitor's front
page signs in as johnny or signs out.
"""

import asyncio
import itertools
import math
import sys
import tempfile
import threading
import time
from pathlib import Path

which, port = sys.argv[1], int(sys.argv[2])
data = Path(tempfile.mkdtemp(prefix="kelso-gw-preview-"))
sys.path.insert(0, str(Path(__file__).parent.parent / "gw"))

import db  # noqa: E402
import frontend  # noqa: E402
import rules  # noqa: E402
import uvicorn  # noqa: E402
import web  # noqa: E402
from conftest import (  # noqa: E402
  FakeCloudflare,
  FakeDNS,
  FakeFrontend,
  add_account,
  grant_account,
  look,
  set_network,
)
from fastapi import Request  # noqa: E402
from fastapi.responses import RedirectResponse  # noqa: E402
from server import Config, Gateway  # noqa: E402

import apps  # noqa: E402

MEALIE = {"kind": "header", "header_names": ["X-Forwarded-User"]}
SAFARI = (
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
  "(KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)
ANDROID = "Mozilla/5.0 (Linux; Android 14) Chrome/131.0 Mobile"

cfg = Config(
  data_dir=data,
  admin_password="preview-password",
  totp_key="test-totp-key",
  link_key="preview-link-key",
  instance_id="beef",
  app_id="net.klso.kelso-gw",
  kelso_source="https://github.com/nepthar/kelso",
  kelso_commit="e294823" + "0" * 33,
  dev_mode=True,
  extra_lan_subnets=("100.64.0.0/10", "fd7a:115c:a1e0::/48"),
)
db.migrate(cfg.db_path)
fake = FakeFrontend()
fake.acme_account = "https://acme-v02.api.letsencrypt.org/acme/acct/123456"
fake.certificates = [
  {
    "name": "*.example.com",
    "ready": True,
    "issuer": "Let's Encrypt R11",
    "not_before": "2026-12-01T00:00:00Z",
    "not_after": "2027-03-01T00:00:00Z",
    "error": "",
  },
  {
    "name": "*.media.example.com",
    "ready": False,
    "issuer": "",
    "not_after": "",
    "error": "",
  },
]
fake.relay = {
  "address": "192.0.2.1:43010",
  # Not in the frontend's status yet: where the relay sees the gateway from.
  "seen_from": "203.0.113.80",
  "connected": True,
  "addresses": 3,
  "bytes_in": 0,
  "bytes_out": 0,
  "active": 6,
  "slots": 256,
  "limit": 256,
  "admission": {"limit": 1024, "close": False},
  "version": 5,
  "closed": {"full": 0, "address-limit": 14, "unknown-name": 61, "stalled": 3},
  "dropped": {},
  "since": "2026-12-15T09:58:00Z",
  "error": "",
  "names": [
    {
      "name": "home.example.com",
      "certificate": "ready",
      "relay": "accepted",
    },
    {
      "name": "jellyfin.example.com",
      "certificate": "ready",
      "relay": "accepted",
    },
    {
      "name": "mealie.example.com",
      "certificate": "ready",
      "relay": "pending",
    },
  ],
}
good = f"letsencrypt.org; validationmethods=dns-01; accounturi={fake.acme_account}"
names = FakeDNS()
# photos has a record of its own, which keeps it from the relay. Universal SSL
# adds one for parker.example that Cloudflare's API does not list.
names.caa = {
  "example.com": [good],
  "parker.example": [good, "pki.goog; cansignhttpexchanges=yes"],
  "photos.example.com": ["letsencrypt.org"],
}
names.web = {"home.example.com": ["203.0.113.80"]}
names.lan = {"home.example.com": ["192.168.1.10"]}
zones = FakeCloudflare(("example.com", "parker.example"))
zones.put("example.com", good.replace("123456", "98765"))
zones.put("example.com", "sectigo.com")
zones.put("example.com", "letsencrypt.org", "issuewild")
zones.put("example.com", "mailto:johnny@example.com", "iodef")
zones.put("parker.example", good)
gw = Gateway(
  cfg,
  frontend_transport=fake,
  lookups_with=names.with_(),
  cloudflare_transport=zones.transport,
)
store = gw.store
for name in ("example.com", "parker.example"):
  store.put_domain(name, "preview-dns-token", relay=True)


def route(
  sub,
  app,
  sign_in=None,
  made_by="kelso",
  address="127.0.0.1",
  name="main",
  desc="",
  domain="example.com",
):
  host = f"{sub}.{domain}"
  store.put_route(
    host, app, domain, address, 41000, "http", sign_in, made_by, name, desc
  )


route(
  "mealie",
  "net.klso.mealie",
  MEALIE,
  desc="Recipes and meal plans",
)
JELLYFIN = {
  "lists_accounts": True,
  "open_paths": ["/system/info/public"],
  "login_paths": ["/users/authenticatebyname"],
}
route("jellyfin", "net.klso.jellyfin", MEALIE | JELLYFIN)
route(
  "photos",
  "net.klso.immich",
  {"open_paths": ["/api/"], "login_paths": ["/api/auth/login"]},
)
route("jrnl", "sh.parker.jrnl", desc="A journal", domain="parker.example")
route("notes", "sh.parker.notes", desc="Read and write notes")
route("admin-notes", "sh.parker.notes", name="admin", desc="Manage users and settings")
route("media", "net.klso.demo-media", name="main", desc="TV shows and movies")
route("music-media", "net.klso.demo-media", name="music", desc="Music library")
route("paperless", "net.klso.paperless", MEALIE)
route("tv-media", "route:tv-media", made_by="admin", address="10.0.0.20")
set_network(
  gw.policy, "sh.parker.notes", "notes.example.com", scope="lan", grant="pass"
)
set_network(
  gw.policy, "route:tv-media", "tv-media.example.com", scope="lan", grant="pass"
)
store.set_paused("sh.parker.notes", "admin-notes.example.com", True)
store.set_host_token("preview-token")
store.set_setting("internet_off", "")
store.set_setting("relay_address", "192.0.2.1:43010")
store.add_source("cloudflare", "10.0.0.5", "CF-Connecting-IP")

johnny = add_account(store, "johnny", "Johnny Parker", "preview-password")
maria = add_account(store, "maria", "", "preview-password")
grandpa = add_account(store, "grandpa", "Grandpa Joe", "preview-password")
store.set_profile(johnny, "Johnny Parker", "johnny@example.com")
store.set_active(grandpa, False)
grant_account(gw.policy, "net.klso.mealie", "mealie.example.com", johnny, "steve")
grant_account(
  gw.policy, "net.klso.mealie", "mealie.example.com", johnny, "family", scope="lan"
)
set_network(
  gw.policy, "net.klso.immich", "photos.example.com", scope="internet", grant="api"
)
grant_account(gw.policy, "net.klso.jellyfin", "jellyfin.example.com", johnny, "family")
grant_account(
  gw.policy, "net.klso.immich", "photos.example.com", johnny, None, scope="lan"
)
grant_account(
  gw.policy, "sh.parker.notes", "notes.example.com", johnny, None, scope="lan"
)
grant_account(
  gw.policy, "net.klso.demo-media", "media.example.com", johnny, None, scope="lan"
)
grant_account(
  gw.policy, "net.klso.paperless", "paperless.example.com", johnny, "admin", scope="lan"
)
grant_account(gw.policy, "net.klso.mealie", "mealie.example.com", maria, "family")
for username, scope in (("alice", "any"), ("bob", "lan"), ("carol", "lan")):
  person = add_account(store, username, "", username + "-pa55word!")
  grant_account(gw.policy, "net.klso.mealie", "mealie.example.com", person, scope=scope)
grant_account(
  gw.policy, "sh.parker.notes", "notes.example.com", maria, None, scope="lan"
)
# What Status and Apps point at: a hostname another app took, one whose
# app is stopped, and an app account the app no longer has.
route("wiki", "org.example.old-wiki")
grant_account(
  gw.policy, "org.example.old-wiki", "wiki.example.com", maria, None, scope="lan"
)
store.delete_route("wiki.example.com")
route("wiki", "org.example.wiki")
route("chess", "org.example.chess")
grant_account(
  gw.policy, "org.example.chess", "chess.example.com", johnny, None, scope="lan"
)
store.delete_route("chess.example.com")
route("paperless", "net.klso.paperless", None)
set_network(
  gw.policy, "net.klso.demo-media", "media.example.com", scope="lan", grant="pass"
)
_, phone = store.new_visitor_session("203.0.113.9", ANDROID, johnny)
store.q(
  "UPDATE visitor_sessions SET created = ?, last_seen = ? WHERE id = ?",
  time.time() - 86400,
  time.time() - 7200,
  phone,
)
store.new_visitor_session("192.168.1.40", SAFARI, maria)

now = time.time()
hour = int(now) // 3600 * 3600
store.record_traffic(
  {
    (hour, "192.168.1.40", "mealie.example.com"): (412, 0),
    (hour - 3600, "192.168.1.40", "jellyfin.example.com"): (1288, 3),
    (hour - 7200, "203.0.113.9", "photos.example.com"): (96, 12),
    (hour - 5 * 3600, "198.51.100.23", "mealie.example.com"): (37, 0),
    (hour, "192.168.1.77", "home.example.com"): (18, 0),
  },
  now,
)
store.add_sign_in_attempt(
  "app",
  "198.51.100.23",
  "net.klso.jellyfin",
  None,
  "ok",
  t=int(now - 15),
  host="jellyfin.example.com",
  http_status=200,
)
for ago, kind, address, app, outcome in [
  (30, "domain_account", "192.168.1.40", "net.klso.mealie", "ok"),
  (40, "domain_account", "198.51.100.23", "net.klso.mealie", "wrong"),
  (55, "domain_account", "198.51.100.23", "net.klso.mealie", "refused"),
  (900, "domain_account", "203.0.113.9", "net.klso.jellyfin", "wrong"),
  (5400, "admin", "192.168.1.40", None, "wrong"),
  (30000, "domain_account", "198.51.100.23", None, "wrong"),
]:
  store.add_sign_in_attempt(
    kind,
    address,
    app,
    "maria" if outcome == "ok" else None,
    outcome,
    t=int(now - ago),
  )
for ago, person, app_account, problem in [
  (70, "carol", "carol2", apps.Refused("Jellyfin has no user named carol2")),
  (90, "alice", "alice", apps.Refused("alice is disabled in Jellyfin")),
  (120, "bob", "bob", RuntimeError("Quick Connect is off; turn it on in Jellyfin")),
]:
  jellyfin = "net.klso.jellyfin", "jellyfin.example.com"
  gw.metrics.app_refusal(problem, "192.168.1.40", *jellyfin, person, app_account)
  store.q(
    "UPDATE sign_in_attempts SET t = ? WHERE rowid = last_insert_rowid()",
    int(now - ago),
  )
gw.metrics._auth_log = None
gw.metrics.lockout()


def block(when, note="", lasts="1h", by="admin"):
  return asyncio.run(rules.add(gw, when, note, lasts, by))[0]["id"]


wp = block(
  {"addresses": ["198.51.100.0/24"]},
  "Scanner",
  "7d",
)
agent = block({"user_agent": "sqlmap"}, lasts="forever", by="kelso")
env = block({"path": "/.env", "path_is": "exact", "hosts": ["mealie.example.com"]})
asyncio.run(rules.end(gw, env, "admin"))
fake.rules = [
  {
    "id": wp,
    "hits": 112,
    "last": "2026-12-15T09:58:12Z",
  },
  {
    "id": agent,
    "hits": 3,
    "last": None,
  },
]
look(gw)


def history(hours):
  since = hour + 3600 - hours * 3600
  ts = range(
    since, hour + 3600, 300 if hours <= 24 else 3600 if hours <= 168 else 86400
  )
  wave = [(t, 1 + math.sin((t - since) / 86400 * 2 * math.pi)) for t in ts]
  key = "app/net.klso.kelso-gw/"
  return {
    "since": since,
    "until": hour + 3600,
    "step": 300,
    "metrics": {
      key + 'gw_requests_total{app="mealie",class="2xx"}': [
        {"t": t, "v": 0.4 * w} for t, w in wave
      ],
      key + 'gw_requests_total{app="jellyfin",class="2xx"}': [
        {"t": t, "v": 0.2 + 0.1 * w} for t, w in wave
      ],
      key + 'gw_requests_total{app="immich",class="2xx"}': [
        {"t": t, "v": 0.15 * (2 - w)} for t, w in wave
      ],
      key + "gw_relay_connections": [{"t": t, "v": round(4 + 3 * w)} for t, w in wave],
      key + "gw_relay_addresses": [{"t": t, "v": round(2 + w)} for t, w in wave],
      key + 'gw_relay_refused_total{reason="unknown-name"}': [
        {"t": t, "v": 0.3 * (40 < i < 52)} for i, (t, _) in enumerate(wave)
      ],
      key + 'gw_relay_refused_total{reason="address-limit"}': [
        {"t": t, "v": 0.01 * (i % 20 == 0)} for i, (t, _) in enumerate(wave)
      ],
      key + "gw_blocked_total": [
        {"t": t, "v": 0.05 * (i % 9 == 0) + 0.2 * (40 < i < 52)}
        for i, (t, _) in enumerate(wave)
      ],
      key + 'gw_relay_bytes_total{direction="in"}': [
        {"t": t, "v": 4000 * w} for t, w in wave
      ],
      key + 'gw_relay_bytes_total{direction="out"}': [
        {"t": t, "v": 900000 * (2 - w)} for t, w in wave
      ],
      key + 'gw_throttled_total{app="mealie"}': [
        {"t": t, "v": 0.02 * (t // 300 % 11 == 0)} for t, _ in wave
      ],
      key + 'gw_sign_in_attempts_total{kind="app",outcome="ok"}': [
        {"t": t, "v": 0.005 * (t // 300 % 5 == 0)} for t, _ in wave
      ],
      key + 'gw_sign_in_attempts_total{kind="domain_account",outcome="wrong"}': [
        {"t": t, "v": 0.01 * (t // 300 % 7 == 0)} for t, _ in wave
      ],
    },
    "latest": {},
  }


gw.metrics.fetch = history


@gw.visitor.middleware("http")
async def sign_in_as(request: Request, call_next):
  kind = request.query_params.get("as")
  if not kind:
    return await call_next(request)
  response = RedirectResponse("/", status_code=303)
  response.delete_cookie(gw.web.visitor_cookie)
  if kind == "johnny":
    agent = request.headers["user-agent"]
    token, _ = store.new_visitor_session("127.0.0.1", agent, johnny)
    web.set_cookie(response, gw.web.visitor_cookie, token)
  return response


# The relay as the operator's limit would leave it: over it, connections
# are turned away, and at 0 the open ones finish one by one.
def sample(t):
  asked = ((fake.config or {}).get("relay") or {}).get("limit")
  limit = 256 if asked is None else min(asked, 256)
  wants = round(6 + 3 * math.sin(t / 17) + 2 * math.sin(t / 5))
  if limit == 0:
    wants = max(0, fake.relay["active"] - (int(t) % 4 == 0))
  elif wants > limit:
    fake.relay["closed"]["full"] += wants - limit
  fake.relay["active"] = min(wants, limit) if limit else wants
  fake.relay["limit"] = limit
  fake.relay["admission"] = {"limit": 1024 if asked is None else asked, "close": False}
  gw.metrics.sample_relay(t, fake.relay)
  gw.metrics.count(
    [
      {
        "class": "2xx",
        "client": "192.168.1.40",
        "host": "mealie.example.com",
        "app": "net.klso.mealie",
        "count": int(3 + 2 * math.sin(t / 11)),
      }
    ],
    t,
  )


fake.host_bytes = {host: 0 for app in gw.routes.loaded().values() for host in app.hosts}
fake.host_bytes[gw.auth_host] = 0


def traffic():
  for t in range(int(now) - 300, int(now)):
    sample(t)
  paths = ["/", "/recipes", "/api/users/self", "/web/index.html", "/missing"]
  # Visitors from the internet before the page opened, for a rule to be tried on.
  scans = ["/wp-login.php", "/.env", "/", "/recipes", "/api/users/self", "/xmlrpc.php"]
  for n in range(1, 301):
    scanner = n % 3 == 0
    fake.requests.append(
      {
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 2 * (301 - n))),
        "client": f"198.51.100.{20 + n % 5}"
        if scanner
        else ["2600:100e:b03f:4298::b599", "203.0.113.9", "192.0.2.44"][
          n % 3 - 1 + n % 2
        ],
        "origin": "internet",
        "via": "relay",
        "host": ["mealie", "jellyfin", "photos"][n % 3 if not scanner else n % 2]
        + ".example.com",
        "method": "POST" if scanner and n % 2 else "GET",
        "path": scans[n % 6 if scanner else 2 + n % 3],
        "status": 403 if n % 9 == 0 else 404 if scanner else 200,
        "ms": 3 * (1 + n % 4),
        "user_agent": "<b>sqlmap</b>/1.8" if n % 9 == 0 else SAFARI,
        "rule": agent if n % 9 == 0 else "",
        "blockable": True,
      }
    )
  for n in itertools.count(301):
    sample(time.time())
    for i, sub in enumerate(["jellyfin", "photos", "mealie", "music-media"]):
      fake.host_bytes[sub + ".example.com"] += round(
        180000 * (1 + math.sin(n / 3 + i * 1.7)) ** 3
      )
    if n % 41 == 1:
      gw.metrics.throttle("mealie")
    fake.requests.append(
      {
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "client": f"192.168.1.{40 + n % 3}"
        if n % 4
        else ["2600:100e:b03f:4298::b599", "198.51.100.23"][n // 4 % 2],
        "origin": "lan" if n % 4 else "internet",
        "via": "direct" if n % 4 else ["relay", "web"][n // 4 % 2],
        "source": "cloudflare" if n % 8 == 4 else "",
        "host": ["mealie", "jellyfin", "home"][n % 3] + ".example.com",
        "method": "GET",
        "path": paths[n % 5],
        "status": 403 if n % 8 == 4 else 404 if n % 5 == 4 else 200,
        "ms": 3 * (1 + n % 4),
        "user_agent": SAFARI if n % 4 else "<b>sqlmap</b>/1.8",
        "rule": agent if n % 8 == 4 else "",
        "blockable": not n % 4,
      }
    )
    time.sleep(1)


async def by_admin_port(scope, receive, send):
  if scope["type"] == "http":
    key = (frontend.ADMIN_HEADER.lower().encode(), cfg.link_key.encode())
    scope["headers"] = [*scope["headers"], key]
  await gw.admin(scope, receive, send)


if which == "admin":
  threading.Thread(target=traffic, daemon=True).start()
app = gw.visitor if which == "visitor" else by_admin_port
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
