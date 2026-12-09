"""The gateway service entrypoint: wires Config, Store, RouteCache, Kelsod, Throttle, AppSessions.

Only Traefik reaches :8000 (visitor/ForwardAuth) and :8001 (admin/route API).
"""

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path

import admin as admin_app
import db
import sessions as app_sessions
import throttle as throttle_mod
import traefik
import uvicorn
import uvloop
import visitor as visitor_app
import web

import apps


@dataclass
class Config:
  """Runtime settings for one Gateway instance, loaded once at startup."""

  data_dir: Path
  traefik_dir: Path
  domain: str
  auth_label: str = "auth"
  api_token: str = ""
  admin_password: str = ""
  socket_path: str = ""
  sign_in_api: str = ""
  access_log: Path = Path("/log/access.log")
  instance_id: str = ""
  acme_ca: str = ""
  dns_provider: str = ""
  dev_mode: bool = False

  @classmethod
  def from_env(cls) -> "Config":
    return cls(
      data_dir=Path(os.environ.get("GW_DATA", "/data")),
      traefik_dir=Path(os.environ.get("GW_TRAEFIK", "/traefik")),
      domain=os.environ.get("GW_DOMAIN", "").strip().lower(),
      auth_label=os.environ.get("GW_AUTH_SUBDOMAIN") or "auth",
      api_token=os.environ.get("GW_API_TOKEN", ""),
      admin_password=os.environ.get("GW_ADMIN_PASSWORD", ""),
      socket_path=os.environ.get("KELSO_GATEWAY_SOCKET", ""),
      sign_in_api=os.environ.get("KELSO_GATEWAY_API", "").strip(),
      access_log=Path(os.environ.get("GW_ACCESS_LOG", "/log/access.log")),
      instance_id=os.environ.get("GW_ID", "").strip(),
      acme_ca=os.environ.get("GW_ACME_CA", "").strip(),
      dns_provider=os.environ.get("GW_DNS_PROVIDER", "").strip(),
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
  """One running gateway instance: owns all state, caches, locks, and both FastAPI apps."""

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
    self.throttle = throttle_mod.Throttle(
      lambda: (
        self.store.settings["attempts_per_minute"],
        self.store.settings["attempts_per_minute_global"],
      )
    )
    self.sessions = app_sessions.AppSessions(self.store, self.kelsod)
    self.store.set_on_sign_ins_ended(self.sessions.wake)
    self.web = web.Web(config.instance_id, dev_mode=config.dev_mode)
    self.visitor = visitor_app.build_visitor(self)
    self.admin = admin_app.build_admin(self)

  def write_traefik(self) -> None:
    traefik.write_traefik(
      self.config.traefik_dir,
      self.routes.loaded(),
      self.store.all_access(),
      self.config.domain,
      self.config.auth_host,
    )

  def traefik_config(self) -> dict:
    return traefik.traefik_config(
      self.routes.loaded(),
      self.store.all_access(),
      self.config.domain,
      self.config.auth_host,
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
  try:
    await asyncio.gather(
      uvicorn.Server(plain).serve(),
      uvicorn.Server(behind).serve(),
      admin_app.trim_access_log(cfg.access_log),
      gw.sessions.run(),
    )
  finally:
    gw.close()


if __name__ == "__main__":
  # asyncio.run would use the stock loop; uvicorn only picks uvloop when it
  # starts the loop itself.
  uvloop.run(main())
