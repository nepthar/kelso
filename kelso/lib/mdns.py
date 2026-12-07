"""Which names kelsod announces over mDNS: one per non-admin route of a running app.

kelsod does the announcing (`kelso/daemon/mdns.py`) and records, per app, what it
announced and what it could not; this module works out the names and reads those
records back for `status`, `doctor` and the web UI.
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass

from kelso.lib.apps import AppID
from kelso.lib.config import LOCAL_DOMAIN
from kelso.lib.kelso import KelsoCtx
from kelso.lib.routes.gateway import auth_subdomain, gateway_app
from kelso.lib.run_layout import loaded_routes, route_host_port
from kelso.lib.store import AppStore

logger = logging.getLogger("kelso.mdns")

MDNS_SUFFIX = ".local"
# Filed under this name in a gateway app's announced names; not a route of it.
SIGN_IN_HOST = "sign-in host"
# App meta kelsod keeps: {route: name} it announces, and the names it could not.
MDNS_NAMES = "mdns_names"
MDNS_CONFLICTS = "mdns_conflicts"


@dataclass(frozen=True)
class Announcement:
  app: AppID
  route: str
  name: str
  scheme: str
  port: int


def wanted(ctx: KelsoCtx, running: Collection[str]) -> list[Announcement]:
  found = []
  for app in sorted(ctx.inventory.loaded):
    if app not in running:
      continue
    try:
      spec = ctx.loaded_spec(app)
      routes = loaded_routes(app, ctx)
    except (ValueError, TypeError) as e:
      logger.warning("%s: not announcing its routes: %s", app, e)
      continue
    if spec is None:
      continue
    for name, route in sorted(routes.items()):
      declared = spec.routes.get(name)
      if declared is None or declared.admin or not route.subdomain:
        continue
      if port := route_host_port(spec, name, route):
        found.append(
          Announcement(app, name, route.subdomain + MDNS_SUFFIX, route.scheme, port)
        )
  found.extend(_sign_in_hosts(ctx, running))
  return found


def _sign_in_hosts(ctx: KelsoCtx, running: Collection[str]) -> list[Announcement]:
  """`auth.local` for each running gateway app that serves `local`."""
  found = {}
  for conf in ctx.config.route_providers.values():
    app = gateway_app(conf)
    if conf.kind == "gateway" and conf.domain == LOCAL_DOMAIN and app in running:
      name = auth_subdomain(ctx, app) + MDNS_SUFFIX
      found[name] = Announcement(app, SIGN_IN_HOST, name, "http", 80)
  return list(found.values())


def announced(store: AppStore) -> dict[str, str]:
  return store.get_meta(MDNS_NAMES) or {}


def conflicts(store: AppStore) -> list[str]:
  return store.get_meta(MDNS_CONFLICTS) or []
