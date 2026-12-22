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
import server  # noqa: E402
import uvloop  # noqa: E402
from grants import Choice, GrantChange  # noqa: E402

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
gw.store.put_domain("example.com", "rig-dns-token")
gw.store.set_host_token(cfg.api_token)
app_host, app_port = rig["RIG_APP"].split(":")
gated = {"kind": None, "header_names": [], "accounts": [], "login_paths": ["/login"]}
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
  for lan in (True, False):
    scope = db.Scope.LAN if lan else db.Scope.INTERNET
    choice = Choice.API if auth else Choice.NORMAL
    gw.policy.save(GrantChange(app, f"{name}.example.com", None, scope, choice))
  gw.store.set_internet(app, f"{name}.example.com", internet)
rig_account = asyncio.run(
  gw.store.add_domain_account("rig", "Rig", rig["RIG_PASSWORD"])
)
gw.policy.save(
  GrantChange(
    "net.klso.gated", "gated.example.com", rig_account, db.Scope.ANY, Choice.NORMAL
  )
)
gw.store.set_setting("relay_address", rig["RIG_RELAY"])
gw.store.set_setting("relay_key", rig["RIG_RELAY_KEY"])
gw.store.q(
  "INSERT INTO connectors (name, label, created) VALUES ('rig', ?, ?)",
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
