"""Only Traefik reaches :8000 (visitor/ForwardAuth) and :8001 (admin/route API);
kelso collects :8002/metrics.
"""

import asyncio
import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

import admin
import app_sessions
import check
import db
import metrics
import throttle
import traefik
import uvicorn
import uvloop
import visitor
import web
from fastapi import Response
from presentation import STATIC
from shared import Shared

import apps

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
  traefik_dir: Path
  domain: str
  auth_label: str = "home"
  api_token: str = ""
  admin_password: str = ""
  socket_path: str = ""
  sign_in_api: str = ""
  access_log: Path = Path("/log/access.log")
  instance_id: str = ""
  acme_ca: str = ""
  dns_provider: str = ""
  app_socket: str = ""
  app_id: str = ""
  dev_mode: bool = False
  # Its Docker network's gateways; None, unknown, sorts every visitor as internet.
  docker_gateways: frozenset | None = None

  @classmethod
  def from_env(cls) -> "Config":
    return cls(
      data_dir=Path(os.environ.get("GW_DATA", "/data")),
      traefik_dir=Path(os.environ.get("GW_TRAEFIK", "/traefik")),
      domain=os.environ.get("GW_DOMAIN", "").strip().lower(),
      auth_label=os.environ.get("GW_AUTH_SUBDOMAIN") or "home",
      api_token=os.environ.get("GW_API_TOKEN", ""),
      admin_password=os.environ.get("GW_ADMIN_PASSWORD", ""),
      socket_path=os.environ.get("KELSO_GATEWAY_SOCKET", ""),
      sign_in_api=os.environ.get("KELSO_GATEWAY_API", "").strip(),
      access_log=Path(os.environ.get("GW_ACCESS_LOG", "/log/access.log")),
      instance_id=os.environ.get("GW_ID", "").strip(),
      acme_ca=os.environ.get("GW_ACME_CA", "").strip(),
      dns_provider=os.environ.get("GW_DNS_PROVIDER", "").strip(),
      app_socket=os.environ.get("KELSO_APP_SOCKET", ""),
      app_id=os.environ.get("KLSO_ID", ""),
      # main and proxy share the app's one network, so they agree on these.
      docker_gateways=web.network_gateways(),
    )

  @property
  def db_path(self) -> Path:
    return self.data_dir / "gateway.db"

  @property
  def auth_host(self) -> str:
    return f"{self.auth_label}.{self.domain}"

  @property
  def issuer(self) -> str:
    ca = self.acme_ca or "Let's Encrypt"
    return f"{ca}, by DNS-01 at {self.dns_provider}"


class Gateway:
  def __init__(self, config: Config, *, kelsod_transport=None):
    self.config = config
    self.store = db.Store(config.db_path)
    self.routes = apps.RouteCache(self.store, config.domain)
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
    self.lockdowns = throttle.Lockdowns(
      lambda: self.store.settings, on_lockdown=self.metrics.lockdown
    )
    self.checks = check.Checks()
    self.sessions = app_sessions.AppSessions(self.store, self.kelsod)
    self.store.set_on_sign_ins_ended(self.sessions.wake)
    self.web = web.Web(
      config.instance_id,
      dev_mode=config.dev_mode,
      theme=lambda: self.store.settings.get("theme"),
    )
    self.visitor = visitor.build_visitor(self)
    self.admin_key = secrets.token_urlsafe(24)
    self.admin = admin.build_admin(self)
    self.metrics_app = metrics.build_metrics(self)
    self._icon_slots = asyncio.Semaphore(2)
    self._icon_fills = Shared()
    self.app_icon = lambda app_id: apps.app_icon(config.app_socket, app_id)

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

  def write_traefik(self) -> None:
    traefik.write_traefik(
      self.config.traefik_dir,
      self.routes.loaded(),
      self.store.access,
      self.config.domain,
      self.config.auth_host,
      self.admin_key,
    )

  def close(self) -> None:
    self.store.close()


async def main() -> None:
  logging.basicConfig(level=logging.INFO, format="%(message)s")
  cfg = Config.from_env()
  gw = Gateway(cfg)
  gw.store.set_host_token(cfg.api_token)
  gw.store.end_admin_sessions()
  gw.write_traefik()
  plain = uvicorn.Config(gw.visitor, host="0.0.0.0", port=8000, log_level="warning")
  behind = uvicorn.Config(gw.admin, host="0.0.0.0", port=8001, log_level="warning")
  counts = uvicorn.Config(
    gw.metrics_app, host="0.0.0.0", port=8002, log_level="warning"
  )
  try:
    await asyncio.gather(
      uvicorn.Server(plain).serve(),
      uvicorn.Server(behind).serve(),
      uvicorn.Server(counts).serve(),
      gw.metrics.run(cfg.access_log),
      gw.sessions.run(),
    )
  finally:
    gw.close()


if __name__ == "__main__":
  # asyncio.run would use the stock loop; uvicorn only picks uvloop when it
  # starts the loop itself.
  uvloop.run(main())
