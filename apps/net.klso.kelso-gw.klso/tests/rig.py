"""The real controller for fe/rig_test.go, which runs the real frontend and relay.
It stops when its stdin closes, so it never outlives them.
"""

import asyncio
import contextlib
import io
import os
import signal
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "gw"))

import db  # noqa: E402
import dns.message  # noqa: E402
import dns.rrset  # noqa: E402
import frontend  # noqa: E402
import pyotp  # noqa: E402
import server  # noqa: E402
import uvloop  # noqa: E402
from policy import Grant, Level  # noqa: E402

import apps  # noqa: E402

# Nothing here runs in Docker, so loopback is where the app is.
apps.LOOPBACK = ()
rig = os.environ
control_host, control_port = rig["RIG_CONTROL"].split(":")
frontend.CONTROL = (control_host, int(control_port))
cfg = server.Config(
  data_dir=Path(rig["RIG_DATA"]),
  api_token=rig["RIG_API_TOKEN"],
  admin_password=rig["RIG_PASSWORD"],
  totp_key="test-totp-key",
  link_key=rig["RIG_LINK_KEY"],
)
# It prints an empty table for every migration.
with contextlib.redirect_stdout(io.StringIO()):
  db.migrate(cfg.db_path)


# Public DNS for the rig: example.com's CAA record, and no addresses.
async def ask(node, kind):
  answer = dns.message.make_response(dns.message.make_query(node, kind))
  if (node, kind) == ("example.com", "CAA"):
    answer.answer.append(
      dns.rrset.from_text(
        "example.com.", 300, "IN", "CAA", f'0 issue "{rig["RIG_CAA"]}"'
      )
    )
  return answer


async def lan(name):
  return []


gw = server.Gateway(cfg, lookups_with={"ask": ask, "lan": lan})
gw.store.put_domain("example.com", "rig-dns-token", relay=True)
gw.store.set_host_token(cfg.api_token)
gw.store.set_setting("internet_off", "")
app_host, app_port = rig["RIG_APP"].split(":")
gated = {"kind": None, "header_names": [], "login_paths": ["/login"]}
for name, auth, internet, sign_in in (
  ("open", False, True, None),
  ("gated", True, True, gated),
  ("lan", False, False, None),
):
  app = f"net.klso.{name}"
  gw.store.put_route(
    f"{name}.example.com",
    app,
    "example.com",
    app_host,
    int(app_port),
    "http",
    sign_in,
    "kelso",
  )
  scopes = (db.Scope.LAN, db.Scope.INTERNET) if internet else (db.Scope.LAN,)
  for scope in scopes:
    level = Level.API if auth else Level.PASS
    gw.policy.create(Grant(app, f"{name}.example.com", None, scope, level))
rig_account = gw.store.add_domain_account("rig", "Rig")
otp = pyotp.TOTP(pyotp.random_base32())
gw.store.set_totp(rig_account, otp.secret, 0)
(cfg.data_dir / "code").write_text(otp.now())
asyncio.run(gw.store.set_password(rig_account, rig["RIG_PASSWORD"]))
gw.policy.create(
  Grant("net.klso.gated", "gated.example.com", rig_account, db.Scope.ANY, Level.PASS)
)
gw.store.set_setting("relay_address", rig["RIG_RELAY"])
gw.store.set_setting("relay_key", rig["RIG_RELAY_KEY"])
gw.store.q(
  "INSERT INTO sources VALUES ('rig', ?, '10.0.0.5', 'CF-Connecting-IP', ?)",
  rig["RIG_WEB_LABEL"],
  time.time(),
)


def stop_with_stdin():
  sys.stdin.read()
  os.kill(os.getpid(), signal.SIGTERM)


threading.Thread(target=stop_with_stdin, daemon=True).start()
ports = tuple(int(p) for p in rig["RIG_PORTS"].split(","))
uvloop.run(server.serve(gw, ports, host="127.0.0.1"))
gw.close()
