"""Only the frontend reaches :8000 (visitor/forward-auth) and :8001 (admin/route
API); kelso collects :8002/metrics.
"""

import asyncio
import contextlib
import logging
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path

import admin
import app_sessions
import check
import db
import frontend
import metrics
import rules
import throttle
import uvicorn
import uvloop
import visitor
import web
from fastapi import Response
from presentation import STATIC
from shared import Shared

import apps

log = logging.getLogger("kelso.gw")
DRAWN_ICON = ("image/svg+xml", (STATIC / "icons" / "app.svg").read_bytes())
# Icons come from apps but are served from this origin: they must not run anything.
ICON_HEADERS = {
  "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
  "X-Content-Type-Options": "nosniff",
  "Cache-Control": "private, max-age=60",
}


@dataclass
class Config:
  data_dir: Path
  auth_label: str = "home"
  api_token: str = ""
  admin_password: str = ""
  link_key: str = ""
  socket_path: str = ""
  sign_in_api: str = ""
  instance_id: str = ""
  app_socket: str = ""
  app_id: str = ""
  dev_mode: bool = False

  @classmethod
  def from_env(cls) -> "Config":
    return cls(
      data_dir=Path(os.environ.get("GW_DATA", "/data")),
      auth_label=os.environ.get("GW_AUTH_SUBDOMAIN", "").strip().lower() or "home",
      api_token=os.environ.get("GW_API_TOKEN", ""),
      admin_password=os.environ.get("GW_ADMIN_PASSWORD", ""),
      link_key=os.environ.get("GW_LINK_KEY", ""),
      socket_path=os.environ.get("KELSO_GATEWAY_SOCKET", ""),
      sign_in_api=os.environ.get("KELSO_GATEWAY_API", "").strip(),
      instance_id=os.environ.get("GW_ID", "").strip(),
      app_socket=os.environ.get("KELSO_APP_SOCKET", ""),
      app_id=os.environ.get("KLSO_ID", ""),
    )

  @property
  def db_path(self) -> Path:
    return self.data_dir / "gateway.db"


class Gateway:
  def __init__(self, config: Config, *, kelsod_transport=None, frontend_transport=None):
    self.config = config
    self.store = db.Store(config.db_path)
    if not self.store.settings.get("relay_key"):
      self.store.new_relay_key()
    self.routes = apps.RouteCache(self.store)
    self.kelsod = apps.Kelsod(
      self.store,
      socket_path=config.socket_path,
      api_url=config.sign_in_api,
      transport=kelsod_transport,
    )
    self.metrics = metrics.Metrics(
      self.store,
      self.routes,
      socket_path=config.app_socket,
      app_id=config.app_id,
    )

    self.throttle = throttle.Throttle(on_lockout=self.metrics.lockout)
    self.lockdowns = throttle.Lockdowns(lambda: self.store.settings)
    self.checks = check.Checks()
    self.sessions = app_sessions.AppSessions(self.store, self.kelsod)
    self.store.set_on_sign_ins_ended(self.sessions.wake)
    self.web = web.Web(
      config.instance_id,
      dev_mode=config.dev_mode,
      theme=lambda: self.store.settings.get("theme"),
    )
    self.frontend = frontend.Frontend(config.link_key, transport=frontend_transport)
    self._pushing = asyncio.Lock()
    self.visitor = visitor.build_visitor(self)
    self.admin = admin.build_admin(self)
    self.metrics_app = metrics.build_metrics(self)
    self._icon_slots = asyncio.Semaphore(2)
    self._icon_fills = Shared()
    self.app_icon = lambda app_id: apps.app_icon(config.app_socket, app_id)

  # Empty until a domain is added: then nothing signs in at the gateway.
  @property
  def auth_host(self) -> str:
    domain = self.store.sign_in_domain
    return f"{self.config.auth_label}.{domain}" if domain else ""

  # What the gateway keeps a host name for, if anything.
  def reserved(self, host: str) -> str:
    if not self.store.sign_in_domain:
      return ""
    if host == self.auth_host:
      return "the sign-in host"
    label, _, domain = host.partition(".")
    if domain == self.store.sign_in_domain and self.store.is_connector(label):
      return "a web gateway"
    return ""

  async def icon_response(self, app_id: str) -> Response:
    found = None
    # This host's kelsod only knows its own apps.
    if not app_id.startswith(apps.OWN) and "@" not in app_id:
      found = await self._icon_fills.ask(app_id, lambda: self._fetch_icon(app_id))
    kind, body = found or DRAWN_ICON
    return Response(body, media_type=kind, headers=ICON_HEADERS)

  async def _fetch_icon(self, app_id: str) -> tuple[str, bytes] | None:
    # Shares the default executor with sign-ins; take only a little of it.
    async with self._icon_slots:
      return await asyncio.to_thread(self.app_icon, app_id)

  async def _push_locked(self, resync: bool = False) -> str:
    desired = frontend.config_document(
      self.routes.loaded(),
      self.store.access,
      self.store.domains,
      self.store.sign_in_domain,
      self.auth_host,
      self.store.settings,
      self.store.connectors(),
      rules.active(self.store),
      self.lockdowns.app_deadlines(),
    )
    before = self.frontend.error
    problem = await asyncio.to_thread(self.frontend.push, desired, resync)
    # The page shown next reads the status: let it show what was just taken.
    if not problem and not resync:
      await asyncio.to_thread(self.frontend.refresh_status)
    if problem and problem != before:
      log.warning("%s", problem)
    return problem

  # Empty when the frontend took it; else what to show the operator. Either
  # way the change is kept, and follow_frontend sends it again.
  async def push(self, resync: bool = False) -> str:
    # The document is built under the lock, so the last one sent is the newest.
    async with self._pushing:
      return await self._push_locked(resync)

  # Returns whether what it counted locked an app down, which the frontend is
  # still to hear of.
  async def drain_frontend(self) -> bool:
    locked = False
    # The second drain acknowledges the first at once: a stopping frontend
    # waits for that before it exits.
    for _ in range(2):
      try:
        drained = await asyncio.to_thread(self.frontend.drain)
      except (frontend.Unreachable, frontend.Refused) as e:
        if not self.frontend.unreachable:
          log.warning("no counts from the frontend: %s", e)
        return locked
      self.metrics.count(drained["rows"], time.time())
      if logins := drained.get("logins"):
        self.metrics.app_logins(logins)
      self.frontend.ack = drained["batch"]
      for key, times in drained["denied"].items():
        if self.lockdowns.count(key, times):
          self.metrics.lockdown()
          locked = locked or key != throttle.SIGN_IN
      if not drained["rows"]:
        break
    return locked

  async def sync_frontend(self) -> None:
    locked = await self.drain_frontend()
    async with self._pushing:
      if await asyncio.to_thread(self.frontend.stale) or locked:
        await self._push_locked(resync=True)
    if not self.frontend.unreachable:
      rules.settle(self)
      known = self.frontend.status or {}
      self.metrics.sample_relay(
        time.time(), known.get("relay"), known.get("blocked", 0)
      )

  async def follow_frontend(self) -> None:
    while True:
      await self.sync_frontend()
      await asyncio.sleep(2)

  def close(self) -> None:
    self.store.close()


# uvicorn's own signal handling stops one server and knows nothing of the rest.
class Server(uvicorn.Server):
  def capture_signals(self):
    return contextlib.nullcontext()


# Docker kills the process 10 seconds after asking it to stop.
STOP_SECONDS = 3


async def serve(gw: Gateway, ports=(8000, 8001, 8002), host: str = "0.0.0.0") -> None:
  servers = [
    Server(
      uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        timeout_graceful_shutdown=STOP_SECONDS,
      )
    )
    for app, port in zip((gw.visitor, gw.admin, gw.metrics_app), ports, strict=True)
  ]

  def stop() -> None:
    for server in servers:
      server.should_exit = True

  loop = asyncio.get_running_loop()
  for sig in (signal.SIGTERM, signal.SIGINT):
    loop.add_signal_handler(sig, stop)
  async with asyncio.TaskGroup() as tasks:
    background = [
      tasks.create_task(job)
      for job in (gw.follow_frontend(), gw.metrics.run(), gw.sessions.run())
    ]
    await asyncio.gather(*(server.serve() for server in servers))
    for job in background:
      job.cancel()
  await gw.drain_frontend()
  await gw.metrics.flush(time.time())


async def main() -> None:
  logging.basicConfig(level=logging.INFO, format="%(message)s")
  cfg = Config.from_env()
  gw = Gateway(cfg)
  gw.store.set_host_token(cfg.api_token)
  gw.store.end_admin_sessions()
  try:
    await serve(gw)
  finally:
    gw.close()


if __name__ == "__main__":
  # asyncio.run would use the stock loop; uvicorn only picks uvloop when it
  # starts the loop itself.
  uvloop.run(main())
