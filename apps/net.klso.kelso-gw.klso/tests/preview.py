"""Serves the sign-in host or the admin page over plain http with made-up data, for a look.

  ./dev.sh preview visitor 9795
  ./dev.sh preview admin 9797

The domain accounts are johnny and maria, password "preview-password", which
is also the admin password; grandpa is deactivated. `?as=passcode` on the
visitor's front page signs the browser in with a passcode instead;
`?as=nobody` signs it out.
"""

import asyncio
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

which, port = sys.argv[1], int(sys.argv[2])
data = Path(tempfile.mkdtemp(prefix="kelso-gw-preview-"))
sys.path.insert(0, str(Path(__file__).parent.parent / "gw"))

import db  # noqa: E402
import uvicorn  # noqa: E402
import web  # noqa: E402
from fastapi import Request  # noqa: E402
from fastapi.responses import RedirectResponse  # noqa: E402
from server import Config, Gateway  # noqa: E402

MEALIE = {"level": "header", "header_names": ["X-Forwarded-User"]}
SAFARI = (
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
  "(KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)
ANDROID = "Mozilla/5.0 (Linux; Android 14) Chrome/131.0 Mobile"

cfg = Config(
  data_dir=data,
  traefik_dir=data,
  domain="example.com",
  admin_password="preview-password",
  instance_id="beef",
  dns_provider="cloudflare",
  access_log=data / "access.log",
  dev_mode=True,
)
db.migrate(cfg.db_path)
gw = Gateway(cfg)
store = gw.store


def route(sub, app, sign_in=None, made_by="kelso", address="127.0.0.1"):
  store.put_route(sub, app, "example.com", address, 41000, "http", sign_in, made_by)


route("mealie", "net.klso.mealie", MEALIE | {"accounts": ["admin", "family", "steve"]})
route("jellyfin", "net.klso.jellyfin", MEALIE | {"accounts": ["family", "kids"]})
route("photos", "net.klso.immich")
route("notes", "sh.parker.notes")
route("tv.media", "route:tv.media", made_by="admin", address="10.0.0.20")
for app in ("net.klso.mealie", "net.klso.jellyfin", "net.klso.immich"):
  store.set_auth(app, True)
store.set_paused("sh.parker.notes", True)
asyncio.run(store.add_passcode("net.klso.mealie", "guests", "guest-pass", None))
asyncio.run(
  store.add_passcode("net.klso.jellyfin", "living-room", "tv-pass-1", "family")
)
store.set_host_token("preview-token")

asyncio.run(store.add_domain_account("johnny", "Johnny Parker", "preview-password"))
asyncio.run(store.add_domain_account("maria", "", "preview-password"))
asyncio.run(store.add_domain_account("grandpa", "Grandpa Joe", "preview-password"))
johnny, maria = (
  asyncio.run(store.check_domain_account(n, "preview-password"))["id"]
  for n in ("johnny", "maria")
)
store.set_profile(johnny, "Johnny Parker", "johnny@example.com")
store.set_active(
  asyncio.run(store.check_domain_account("grandpa", "preview-password"))["id"], False
)
store.put_grant(johnny, "net.klso.mealie", "steve")
store.put_grant(johnny, "net.klso.jellyfin", "family")
store.put_grant(johnny, "net.klso.immich", None)
store.put_grant(maria, "net.klso.mealie", "family")
store.put_grant(maria, "sh.parker.notes", None)
_, phone = store.new_visitor_session("203.0.113.9", ANDROID, johnny)
store.q(
  "UPDATE visitor_sessions SET last_seen = ? WHERE id = ?", time.time() - 7200, phone
)
store.new_visitor_session("192.168.1.40", SAFARI, maria)
_, guest = store.new_visitor_session("192.168.1.77", SAFARI)
store.sign_in(guest, "net.klso.mealie", store.passcodes()[1]["id"])


@gw.visitor.middleware("http")
async def sign_in_as(request: Request, call_next):
  kind = request.query_params.get("as")
  if not kind:
    return await call_next(request)
  response = RedirectResponse("/", status_code=303)
  response.delete_cookie(gw.web.visitor_cookie)
  if kind == "passcode":
    token, sid = store.new_visitor_session("127.0.0.1", request.headers["user-agent"])
    store.sign_in(sid, "net.klso.mealie", store.passcodes()[1]["id"])
    web.set_cookie(response, gw.web.visitor_cookie, token)
  return response


def traffic():
  """A made-up request every few seconds, as Traefik would log it."""
  paths = ["/", "/recipes", "/api/users/self", "/web/index.html", "/missing"]
  n = 0
  while True:
    n += 1
    entry = {
      "StartUTC": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
      "ClientHost": f"192.168.1.{40 + n % 3}",
      "RequestHost": ["mealie", "jellyfin", "auth"][n % 3] + ".example.com",
      "RequestMethod": "GET",
      "RequestPath": paths[n % 5],
      "DownstreamStatus": 404 if n % 5 == 4 else 200,
      "Duration": 3_000_000 * (1 + n % 4),
      "entryPointName": "websecure",
    }
    with cfg.access_log.open("a") as f:
      f.write(json.dumps(entry) + "\n")
    time.sleep(3)


if which == "admin":
  threading.Thread(target=traffic, daemon=True).start()
app = gw.visitor if which == "visitor" else gw.admin
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
