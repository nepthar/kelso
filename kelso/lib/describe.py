"""What an app's routes, ports and volumes are, and where each is on this host,
for both the CLI receipts and the web UI. Wording belongs to `receipt` and `views`.
"""

from dataclasses import dataclass

from kelso.lib.backup import VolumeBackup, volume_backup
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import AppRunData, provider_route_urls, route_host_port
from kelso.lib.spec import AppSpec
from kelso.lib.store import ROUTES_UNPUBLISHED


@dataclass(frozen=True)
class RouteFact:
  name: str
  unit: str
  desc: str
  admin: bool
  scheme: str
  container_port: int
  host_port: int | None
  url: str | None
  host_url: str | None
  providers: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class PortFact:
  name: str
  unit: str
  desc: str
  proto: str
  container_port: int
  host_port: int | None
  declared_host_port: int | None


@dataclass(frozen=True)
class VolumeFact:
  name: str
  kind: str
  readonly: bool
  path: str | None
  default_path: str | None
  bind: str | None
  backup: VolumeBackup | None


@dataclass(frozen=True)
class AppDescription:
  routes: tuple[RouteFact, ...]
  ports: tuple[PortFact, ...]
  volumes: tuple[VolumeFact, ...]
  publication_error: str | None
  backup_note: str | None

  def provider_urls(self, route: RouteFact) -> list[str]:
    # A failed start-time registration doesn't identify which routes made it.
    if self.publication_error:
      return []
    return [url for _, url in route.providers]


def describe(
  spec: AppSpec, run_data: AppRunData | None, ctx: KelsoCtx
) -> AppDescription:
  host = ctx.config.link_address
  routes = []
  for name, route in spec.routes.items():
    assigned = run_data.routes.get(name) if run_data else None
    port = route_host_port(spec, name, assigned)
    host_url = f"{route.scheme}://{host}:{port}" if port else None
    providers = provider_route_urls(assigned, ctx.config) if assigned else {}
    routes.append(
      RouteFact(
        name=name,
        unit=route.run_unit_name,
        desc=route.desc,
        admin=route.admin,
        scheme=route.scheme,
        container_port=route.container_port,
        host_port=assigned.host_port if assigned else None,
        url=run_data.route_urls.get(name) if run_data else None,
        host_url=host_url,
        providers=tuple(providers.items()),
      )
    )

  ports = []
  for name, port in spec.ports.items():
    assigned_port = run_data.ports.get(name) if run_data else None
    ports.append(
      PortFact(
        name=name,
        unit=port.run_unit_name,
        desc=port.desc,
        proto=port.proto,
        container_port=port.container_port,
        host_port=assigned_port.host_port if assigned_port else None,
        declared_host_port=None if port.needs_allocation else port.host_port,
      )
    )

  store = ctx.existing_app_store(spec.app) if run_data else None
  binds = store.list_binds() if store else {}
  bulk = store.backed_up_bulk() if store else set()
  dev = run_data is not None and ctx.dev_source(spec.app) is not None
  backup_note = None
  if run_data:
    backup_note = (
      "Backups include the manifest and app config. Back up the dev folder separately."
      if dev
      else "Backups include the loaded bundle and app config."
    )
  volumes = []
  for name, volume in spec.volumes.items():
    link = run_data.volume_links.get(name) if run_data else None
    if volume.kind == "app":
      path = volume.in_bundle
    else:
      path = str(link.source) if link else None
    root = ctx.config.volume_roots.get(volume.kind)
    volumes.append(
      VolumeFact(
        name=name,
        kind=volume.kind,
        readonly=volume.readonly,
        path=path,
        default_path=str(root / spec.app / name) if root else None,
        bind=binds.get(name) if volume.kind == "host" else None,
        backup=volume_backup(volume.kind, name, bulk, dev=dev) if run_data else None,
      )
    )
  error = (
    store.get_meta(ROUTES_UNPUBLISHED)
    if store and any(route.providers for route in routes)
    else None
  )
  return AppDescription(tuple(routes), tuple(ports), tuple(volumes), error, backup_note)
