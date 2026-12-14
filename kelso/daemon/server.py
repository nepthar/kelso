import argparse
import logging
import os
import signal
import socket
import sys
import threading
import time
from pathlib import Path

import uvicorn

from kelso import VERSION
from kelso.daemon.api import create_app
from kelso.jobs import JobRunner
from kelso.lib.activity import BY_KELSOD
from kelso.lib.config import Config, load_config
from kelso.lib.doctor import tool_problems
from kelso.lib.kelso import KelsoCtx
from kelso.lib.kelsod_access import Realm, kelsod_certificate
from kelso.lib.lifecycle import updown
from kelso.lib.util import refuse_root

logger = logging.getLogger("kelsod")

# Anything that can open the admin socket can run every API verb, which is why
# no verb can define a new app.
SOCKET_MODE = 0o660

# sun_path on macOS (108 on Linux). Past it, bind fails naming no path.
MAX_SOCKET_PATH = 104

BACKLOG = 128

# Lets the network that apps' routes publish on come up first at boot.
BOOT_DELAY = 30

LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def _claim_socket_path(path: Path) -> None:
  if len(str(path).encode()) > MAX_SOCKET_PATH:
    raise RuntimeError(
      f"Socket path is {len(str(path).encode())} bytes, over the "
      f"{MAX_SOCKET_PATH}-byte limit the OS allows: {path}\n"
      f"Pass --socket with a shorter path, or move the kelso root."
    )
  if not path.parent.exists():
    path.parent.mkdir(parents=True)
    path.parent.chmod(0o750)
  if not path.exists():
    return

  probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  try:
    probe.settimeout(1.0)
    probe.connect(str(path))
  except OSError:
    logger.warning("removing stale socket at %s", path)
    path.unlink()
    return
  finally:
    probe.close()

  raise RuntimeError(
    f"Another kelsod is already listening on {path}. "
    f"Stop it first, or pass --socket to use a different path."
  )


def _bind_unix(path: Path) -> socket.socket:
  # uvicorn's own uds handling chmods the socket to 0666.
  path.parent.mkdir(parents=True, exist_ok=True)
  _claim_socket_path(path)
  sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  sock.bind(str(path))
  os.chmod(path, SOCKET_MODE)
  sock.listen(BACKLOG)
  return sock


def _bind_tcp(
  host: str, port: int, label: str, *, tokens: bool = False
) -> socket.socket:
  if host not in LOOPBACK:
    logger.warning(
      "kelsod is listening on %s:%d (%s), which is NOT loopback. %s",
      host,
      port,
      label,
      "Anyone who can reach it can try a token."
      if tokens
      else "It has no authentication. Use this only on a trusted network.",
    )
  sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
  sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
  sock.bind((host, port))
  sock.listen(BACKLOG)
  return sock


def _server(app, **tls) -> uvicorn.Server:
  # kelso configures its own logging; uvicorn's would replace it. Forwarded
  # headers would let a caller choose its scheme, which picks token checks.
  return uvicorn.Server(
    uvicorn.Config(app, log_config=None, access_log=False, proxy_headers=False, **tls)
  )


def _exit(*_) -> None:
  raise SystemExit(0)


def serve(config: Config, *, socket_path: Path | None = None) -> None:
  socket_path = socket_path or config.admin_socket_path
  # Read once: a change to [kelsod] takes a restart.
  kelsod = config.kelsod

  def ctx_factory() -> KelsoCtx:
    loaded = load_config()
    if loaded is None:
      raise RuntimeError("Kelso is not initialized; run `kelso system init` first")
    return KelsoCtx(loaded)

  # Containers restart on failure but not at boot: kelsod brings apps back up.
  updown.logger.setLevel(logging.INFO)
  ctx = ctx_factory()
  jobs = JobRunner(ctx_factory, startup_jobs=kelsod.startup_jobs == "on_startup")
  jobs.start()

  def start_apps() -> None:
    logger.warning("kelsod starting apps in %ds", BOOT_DELAY)
    time.sleep(BOOT_DELAY)
    updown.start_always(ctx)
    if kelsod.up_at_boot != "none":
      jobs.submit("up", {"which": kelsod.up_at_boot}, ctx, started_by=BY_KELSOD)

  threading.Thread(target=start_apps, name="kelsod-boot", daemon=True).start()

  app = create_app(ctx_factory, jobs)
  unix = {
    socket_path: Realm.ADMIN,
    config.sign_in_socket_path: Realm.SIGN_IN,
    config.app_socket_path: Realm.APP,
  }
  sockets = []
  for path, realm in unix.items():
    sockets.append(_bind_unix(path))
    app.state.realms[str(path)] = realm
  logger.warning("kelsod %s listening on %s", VERSION, socket_path)
  for port, realm in ((kelsod.port, Realm.ADMIN), (kelsod.sign_in_port, Realm.SIGN_IN)):
    if port is not None:
      sockets.append(_bind_tcp(kelsod.host, port, f"{realm} realm"))
      app.state.realms[port] = realm
      logger.warning(
        "kelsod serving the %s realm on http://%s:%d", realm, kelsod.host, port
      )

  https = None
  if kelsod.https_port is not None:
    cert, key = kelsod_certificate(config)
    https = _server(app, ssl_certfile=cert, ssl_keyfile=key)
    listening = _bind_tcp(kelsod.https_host, kelsod.https_port, "HTTPS", tokens=True)
    https_thread = threading.Thread(
      target=https.run,
      kwargs={"sockets": [listening]},
      name="kelsod-https",
      daemon=True,
    )
    https_thread.start()
    logger.warning(
      "kelsod serving HTTPS on https://%s:%d", kelsod.https_host, kelsod.https_port
    )

  # uvicorn shuts down on SIGTERM, then raises it again for the handler it
  # found. The default one ends the process there, before the `finally` below.
  signal.signal(signal.SIGTERM, _exit)
  try:
    _server(app).run(sockets=sockets)
  finally:
    if https is not None:
      https.should_exit = True
      https_thread.join(timeout=2)
    for path in unix:
      path.unlink(missing_ok=True)
    updown.stop_always(ctx_factory())


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(prog="kelsod", description="Kelso admin daemon")
  parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
  parser.add_argument(
    "--socket",
    metavar="PATH",
    help=(
      "Admin socket path (default: <kelso_root>/var/conn/kelso/admin/admin.sock), to run a "
      "second kelsod on one root. What a machine's kelsod always does is "
      "[kelsod] in config.toml"
    ),
  )
  return parser


def main() -> None:
  logging.basicConfig(
    level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
  )
  args = build_parser().parse_args()

  try:
    refuse_root("kelsod")
    config = load_config()
    if config is None:
      raise RuntimeError("Kelso is not initialized; run `kelso system init` first")
    missing = tool_problems()
    if missing:
      raise RuntimeError(
        "kelsod cannot run without these:\n"
        + "\n".join(f"  {f.subject}: {f.message}" for f in missing)
      )
    serve(config, socket_path=Path(args.socket).expanduser() if args.socket else None)
  except KeyboardInterrupt:
    pass
  except (ValueError, RuntimeError, OSError) as error:
    print(f"Error: {error}", file=sys.stderr)
    raise SystemExit(1) from error
