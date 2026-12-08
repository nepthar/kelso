"""The gateway provider for a gateway app (kelso-gw): one file per app.

Kelso writes `apps/<app-id>.toml` into the gateway app's `temp` volume and is
the only writer of that folder. The file holds the app's routes on this
gateway and its `[sign_in]` table as the manifest wrote it: config references,
never values. The gateway app reads the folder; kelso never talks to it.
"""

from __future__ import annotations

import logging
import os
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import tomlkit

from kelso.lib.apps import AppID
from kelso.lib.config import GATEWAY_APP, GatewayProviderEntry
from kelso.lib.docker import running_apps
from kelso.lib.run_layout import loaded_routes

from .base import (
  GatewayProvider,
  GatewayProviderError,
  RouteSpec,
  refuse_foreign_route,
  route_ip,
)

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

logger = logging.getLogger("kelso.routes")

GATEWAY_VOLUME = "temp"
AUTH_SUBDOMAIN_CONFIG = "auth_subdomain"
DEFAULT_AUTH_SUBDOMAIN = "auth"


def gateway_app(conf: GatewayProviderEntry) -> AppID:
  return AppID(conf.args.get("app") or GATEWAY_APP)


def auth_subdomain(ctx: KelsoCtx, app: AppID) -> str:
  store = ctx.existing_app_store(app)
  value = store.get_config(AUTH_SUBDOMAIN_CONFIG)[1] if store else None
  return value or DEFAULT_AUTH_SUBDOMAIN


class KelsoGatewayProvider(GatewayProvider):
  KIND = "kelso-gw"
  SUPPORTS_SIGN_IN = True

  @classmethod
  def from_config(
    cls, tag: str, conf: GatewayProviderEntry, ctx: KelsoCtx
  ) -> KelsoGatewayProvider:
    app = gateway_app(conf)
    return cls(
      tag=tag,
      domain=conf.domain,
      app=app,
      loaded=ctx.is_loaded(app),
      apps_dir=ctx.config.volume_roots[GATEWAY_VOLUME] / app / GATEWAY_VOLUME / "apps",
      address=lambda: route_ip(ctx),
      auth_subdomain=auth_subdomain(ctx, app),
    )

  def __init__(
    self,
    *,
    tag: str,
    domain: str,
    app: AppID,
    loaded: bool,
    apps_dir: Path,
    address,
    auth_subdomain: str = DEFAULT_AUTH_SUBDOMAIN,
  ):
    self.tag = tag
    self.domain = domain
    self.app = app
    self.loaded = loaded
    self.apps_dir = apps_dir
    self._address = address
    self.auth_subdomain = auth_subdomain

  def _path(self, app: AppID | str) -> Path:
    return self.apps_dir / f"{app}.toml"

  def _files(self) -> dict[str, dict[str, Any]]:
    found = {}
    for path in sorted(self.apps_dir.glob("*.toml")):
      try:
        found[path.stem] = tomllib.loads(path.read_text())
      except (OSError, tomllib.TOMLDecodeError) as e:
        logger.warning("ignoring %s: %s", path, e)
    return found

  def _write(self, app: str, routes: list[dict[str, Any]], sign_in: Any) -> None:
    path = self._path(app)
    if not routes:
      path.unlink(missing_ok=True)
      return
    doc: dict[str, Any] = {"app": app, "routes": routes}
    if sign_in:
      doc["sign_in"] = sign_in
    self.apps_dir.mkdir(parents=True, exist_ok=True)
    # The gateway watches *.toml, so it never sees a half-written file.
    partial = path.with_suffix(".partial")
    partial.write_text(tomlkit.dumps(doc))
    os.replace(partial, path)

  def register_route(self, route: RouteSpec):
    if not self.loaded:
      raise GatewayProviderError(
        f"gateway provider {self.tag} sends routes to {self.app}, which is not "
        f"loaded; run `kelso load {self.app}`"
      )
    owner = self.route_owners().get(route.subdomain)
    if owner is not None and owner != route.app:
      raise refuse_foreign_route(f"{route.subdomain}.{route.domain}", owner)
    routes = [
      existing
      for existing in self._files().get(route.app, {}).get("routes", [])
      if (existing["subdomain"], existing["domain"]) != (route.subdomain, route.domain)
    ]
    routes.append(
      {
        "subdomain": route.subdomain,
        "domain": route.domain,
        "address": self._address(),
        "port": route.port,
        "scheme": route.scheme,
      }
    )
    table = route.sign_in.model_dump(exclude_defaults=True) if route.sign_in else None
    self._write(route.app, routes, table)

  def on_app_started(self, app: AppID, ctx: KelsoCtx) -> None:
    """Write again what running apps have on this gateway when it starts."""
    if app != self.app:
      return
    for other in sorted(running_apps() - {self.app}):
      try:
        spec = ctx.loaded_spec(other)
        routes = loaded_routes(other, ctx)
      except (ValueError, TypeError) as e:
        logger.warning("%s: not sending its routes to %s: %s", other, self.app, e)
        continue
      if spec is None:
        continue
      for assigned in routes.values():
        if self.tag in assigned.providers:
          self.register_route(
            RouteSpec(
              app=AppID(other),
              port=assigned.host_port,
              subdomain=assigned.subdomain,
              domain=self.domain,
              scheme=assigned.scheme,
              sign_in=spec.sign_in,
            )
          )

  def unregister_route(self, subdomain: str, domain: str):
    for app, doc in self._files().items():
      routes = doc.get("routes", [])
      kept = [r for r in routes if (r["subdomain"], r["domain"]) != (subdomain, domain)]
      if len(kept) != len(routes):
        self._write(app, kept, doc.get("sign_in"))

  def _routes(self) -> list[tuple[str, dict[str, Any]]]:
    return [
      (app, route)
      for app, doc in self._files().items()
      for route in doc.get("routes", [])
      if route["domain"] == self.domain
    ]

  def list_routes(self) -> list[tuple[str, str]]:
    return sorted(
      (route["subdomain"], f"{route['address']}:{route['port']}")
      for _, route in self._routes()
    )

  def route_owners(self) -> dict[str, str | None]:
    owners: dict[str, str | None] = {
      route["subdomain"]: app for app, route in self._routes()
    }
    # The gateway's own sign-in host.
    owners[self.auth_subdomain] = self.app
    return owners

  def validate(self) -> list[str]:
    if self.loaded:
      return []
    return [f"{self.app} is not loaded; run `kelso load {self.app}`"]
