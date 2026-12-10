import argparse
import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path

import uvicorn

from kelso import VERSION
from kelso.daemon.api import create_app
from kelso.daemon.app_api import create_app_api
from kelso.daemon.mdns import Announcer
from kelso.daemon.sign_in_api import create_sign_in_app
from kelso.jobs import JobRunner
from kelso.lib.activity import BY_KELSOD
from kelso.lib.config import Config, load_config
from kelso.lib.docker import running_apps
from kelso.lib.doctor import tool_problems
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown
from kelso.lib.util import refuse_root

logger = logging.getLogger("kelsod")

# Owner and group only. The group is the whole access-control story: anything
# that can open this socket can run every verb the API exposes, which is why
# the API exposes no verb that can define a new app.
SOCKET_MODE = 0o660

# sun_path is 104 bytes on macOS and 108 on Linux. Binding past it fails with
# "AF_UNIX path too long", which says nothing about which path or what to do.
MAX_SOCKET_PATH = 104

BACKLOG = 128

# How long kelsod waits before starting apps, so the network an app's routes
# are published on can come up first at boot.
BOOT_DELAY = 30

# How often kelsod brings its mDNS names in line with the apps that are running.
MDNS_SYNC_SECONDS = 10

# Addresses that only a process on this machine can reach.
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


def _bind_tcp(host: str, port: int, label: str = "admin API") -> socket.socket:
  if host not in LOOPBACK:
    # Neither API has authentication: off loopback, that is the network.
    logger.warning(
      "kelsod is listening on %s:%d (%s), which is NOT loopback. It has no "
      "authentication. Use this only on a trusted network.",
      host,
      port,
      label,
    )
  sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
  sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
  sock.bind((host, port))
  sock.listen(BACKLOG)
  return sock


def _server(app) -> uvicorn.Server:
  # kelso configures its own logging; uvicorn's would replace it.
  return uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False))


def serve(config: Config, *, socket_path: Path | None = None) -> None:
  socket_path = socket_path or config.admin_socket_path
  # Read once: a change to [kelsod] takes a restart.
  kelsod = config.kelsod

  def ctx_factory() -> KelsoCtx:
    loaded = load_config()
    if loaded is None:
      raise RuntimeError("Kelso is not initialized; run `kelso init` first")
    return KelsoCtx(loaded)

  # Group 0 lives and dies with kelsod. Containers restart on failure but not
  # at boot, so bringing back whatever else was running is kelsod's job too.
  updown.logger.setLevel(logging.INFO)
  ctx = ctx_factory()
  jobs = JobRunner(ctx_factory, startup_jobs=kelsod.startup_jobs == "on_startup")
  jobs.start()

  def start_apps() -> None:
    logger.warning("kelsod starting apps in %ds", BOOT_DELAY)
    time.sleep(BOOT_DELAY)
    updown.start_kelsod_group(ctx)
    if kelsod.startup_run_level:
      args = {"group": str(kelsod.startup_run_level), "resume": "yes"}
      jobs.submit("up", args, ctx, started_by=BY_KELSOD)

  threading.Thread(target=start_apps, name="kelsod-boot", daemon=True).start()

  announcer = Announcer()

  def announce() -> None:
    while True:
      try:
        announcer.sync(ctx_factory(), running_apps())
      except Exception:  # noqa: BLE001 - a bad sync must not end announcing
        logger.exception("could not update mDNS names")
      time.sleep(MDNS_SYNC_SECONDS)

  threading.Thread(target=announce, name="kelsod-mdns", daemon=True).start()

  sockets = [_bind_unix(socket_path)]
  logger.warning("kelsod %s listening on %s", VERSION, socket_path)
  if kelsod.port is not None:
    sockets.append(_bind_tcp(kelsod.host, kelsod.port))
    logger.warning("kelsod also listening on http://%s:%d", kelsod.host, kelsod.port)

  sign_in_path = config.sign_in_socket_path
  sign_in_sockets = [_bind_unix(sign_in_path)]
  if kelsod.sign_in_port is not None:
    sign_in_sockets.append(_bind_tcp(kelsod.host, kelsod.sign_in_port, "sign-in API"))
    logger.warning(
      "kelsod serving the sign-in API on http://%s:%d",
      kelsod.host,
      kelsod.sign_in_port,
    )
  sign_in = _server(create_sign_in_app(ctx_factory))
  sign_in_thread = threading.Thread(
    target=sign_in.run,
    kwargs={"sockets": sign_in_sockets},
    name="kelsod-sign-in",
    daemon=True,
  )
  sign_in_thread.start()

  app_path = config.app_socket_path
  app_api = _server(create_app_api(ctx_factory))
  app_thread = threading.Thread(
    target=app_api.run,
    kwargs={"sockets": [_bind_unix(app_path)]},
    name="kelsod-app",
    daemon=True,
  )
  app_thread.start()

  try:
    _server(create_app(ctx_factory, jobs)).run(sockets=sockets)
  finally:
    sign_in.should_exit = True
    app_api.should_exit = True
    sign_in_thread.join(timeout=2)
    app_thread.join(timeout=2)
    socket_path.unlink(missing_ok=True)
    sign_in_path.unlink(missing_ok=True)
    app_path.unlink(missing_ok=True)
    announcer.close(ctx_factory())
    updown.stop_kelsod_group(ctx_factory())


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
      raise RuntimeError("Kelso is not initialized; run `kelso init` first")
    # Without docker every app would read as stopped.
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
