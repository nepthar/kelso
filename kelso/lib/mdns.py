"""Which names kelsod announces over mDNS: one per non-admin route of a running app.

kelsod does the announcing (`kelso/daemon/mdns.py`) and records, per app, what it
announced and what it could not; this module works out the names and reads those
records back for `status`, `doctor` and the web UI.
"""

from collections.abc import Collection
from dataclasses import dataclass

from kelso.lib.apps import AppID
from kelso.lib.docker import load_kelso_run_unit_status
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import loaded_routes
from kelso.lib.store import AppStore

MDNS_SUFFIX = ".local"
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


def running_apps() -> set[str]:
  return {
    app
    for app, units in load_kelso_run_unit_status().items()
    if any(unit.state.lower() == "running" for unit in units)
  }


def wanted(ctx: KelsoCtx, running: Collection[str]) -> list[Announcement]:
  found = []
  for app in sorted(ctx.inventory.loaded):
    if app not in running:
      continue
    try:
      spec = ctx.loaded_spec(app)
    except ValueError:
      continue
    if spec is None:
      continue
    for name, route in sorted(loaded_routes(app, ctx).items()):
      declared = spec.routes.get(name)
      if declared is None or declared.admin or not route.subdomain:
        continue
      port = route.container_port if spec.network_mode == "host" else route.host_port
      if port > 0:
        found.append(
          Announcement(app, name, route.subdomain + MDNS_SUFFIX, route.scheme, port)
        )
  return found


def announced(store: AppStore) -> dict[str, str]:
  return store.get_meta(MDNS_NAMES) or {}


def conflicts(store: AppStore) -> list[str]:
  return store.get_meta(MDNS_CONFLICTS) or []
