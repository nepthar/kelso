from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from kelso.lib.apps import AppID
from kelso.lib.manifest import (
  APP_OPTIONS,
  AppSection,
  ConfigError,
  Connection,
  Manifest,
  connection_of,
  parse_manifest,
  unit_connections,
  unlisted_compose_options,
)

KELSO_APP_ID_LABEL = "kelso.app_id"
KELSO_RUN_UNIT_LABEL = "kelso.run_unit"
KELSO_VERSION_LABEL = "kelso.version"
KELSO_SUBDOMAIN_LABEL = "kelso.app_subdomain"

KELSO_CONFIG_ENV_PREFIX = "__KELSO_CONFIG_"

# The route name that maps to the bare app subdomain, not "<name>-<subdomain>".
PRIMARY_ROUTE_NAME = "main"

# Where a config value was declared: [config], [adv_config], or kelso's own
# app options. Front ends group fields by it.
ConfigSection = Literal["config", "advanced", "option"]


@dataclass(frozen=True)
class AppConfig:
  name: str
  secret: bool
  default: str | None
  desc: str | None
  section: ConfigSection = "config"

  def has_default(self) -> bool:
    return not self.secret and self.default is not None

  def env_name(self) -> str:
    return f"{KELSO_CONFIG_ENV_PREFIX}_{self.name}"


@dataclass(frozen=True)
class AppVolume:
  name: str
  kind: str
  readonly: bool = False
  src: str | None = None
  desc: str = ""

  @property
  def run_rel_path(self) -> str:
    return f"./volumes/{self.kind}/{self.name}"

  @property
  def in_bundle(self) -> str:
    return f"$app/{self.src or self.name}"


@dataclass(frozen=True)
class BoundVolume:
  volume: AppVolume
  guest_path: str

  @property
  def readonly(self) -> bool:
    return self.volume.readonly


@dataclass(frozen=True)
class AppRoute:
  route_name: str
  run_unit_name: str
  host_port: int
  container_port: int
  admin: bool
  scheme: Literal["http", "https"]
  desc: str = ""

  def subdomain(self, app_subdomain: str) -> str:
    prefix = "" if self.route_name == PRIMARY_ROUTE_NAME else f"{self.route_name}-"
    return f"{prefix}{app_subdomain}"

  @property
  def needs_allocation(self) -> bool:
    return self.host_port == -1


@dataclass(frozen=True)
class AppPort:
  name: str
  run_unit_name: str
  host_port: int
  container_port: int
  proto: Literal["tcp", "udp"]
  desc: str = ""

  @property
  def needs_allocation(self) -> bool:
    return self.host_port == -1


@dataclass(frozen=True)
class AppRunUnit:
  hostname: str
  image: str
  command: tuple[str, ...] | None
  environment: Mapping[str, str]
  volumes: Mapping[str, BoundVolume]
  routes: Mapping[str, AppRoute]
  ports: Mapping[str, AppPort]
  labels: Mapping[str, str]
  restart: str
  shell: tuple[str, ...]
  # The argv a healthcheck runs, or None to leave the image's own.
  healthcheck: tuple[str, ...] | None
  # Names in `[connections]` this unit lists or its env references. A mounted kind is
  # mounted only into these units; a network kind is app-wide regardless.
  connections: tuple[str, ...]
  compose_extra: Mapping[str, Any]


@dataclass(frozen=True)
class ComposeWarning:
  run_unit: str
  options: Mapping[str, Any]


@dataclass(frozen=True)
class AppCommand:
  name: str
  cmd: str
  run_unit: str
  desc: str


@dataclass(frozen=True)
class AppSpec:
  app: AppID
  manifest: Manifest
  run_units: Mapping[str, AppRunUnit]
  routes: Mapping[str, AppRoute]
  ports: Mapping[str, AppPort]
  config: Mapping[str, AppConfig]
  volumes: Mapping[str, AppVolume]
  commands: Mapping[str, AppCommand]
  connections: Mapping[str, Connection]

  @classmethod
  def from_bytes(cls, data: bytes, app_id: AppID, source: Path) -> "AppSpec":
    return _build(parse_manifest(data, app_id, source), app_id)

  @classmethod
  def from_file(cls, manifest_path: Path, app_id: AppID) -> "AppSpec":
    try:
      data = manifest_path.read_bytes()
    except OSError as e:
      raise ConfigError(f"cannot read manifest {manifest_path}: {e}") from e
    return cls.from_bytes(data, app_id, manifest_path)

  def __getattr__(self, name: str) -> str:
    if name not in AppSection.model_fields:
      raise AttributeError(name)
    return getattr(self.manifest.app, name)

  @property
  def one_shots(self) -> frozenset[str]:
    return frozenset(n for n, unit in self.run_units.items() if unit.restart == "no")

  @property
  def compose_warnings(self) -> tuple[ComposeWarning, ...]:
    extras = {
      n: unlisted_compose_options(u.compose_extra) for n, u in self.run_units.items()
    }
    return tuple(ComposeWarning(n, options) for n, options in extras.items() if options)


def _build(manifest: Manifest, app: AppID) -> AppSpec:
  # One flat namespace: `_validate_config` has already refused a name in both
  # sections. A manifest entry shadows the app option of the same name, keeping
  # the option's description if it gives none.
  sections = (("config", manifest.config), ("advanced", manifest.adv_config))
  config = {
    name: AppConfig(
      name,
      entry.secret,
      entry.default,
      entry.desc or (APP_OPTIONS[name].desc if name in APP_OPTIONS else ""),
      section,
    )
    for section, entries in sections
    for name, entry in entries.items()
  }
  for name, option in APP_OPTIONS.items():
    fallback = AppConfig(name, False, option.default(app), option.desc, "option")
    config.setdefault(name, fallback)
  # `app` volumes are always read-only: a write would be silently discarded by
  # the next `load`.
  volumes = {
    name: AppVolume(name, v.kind, v.kind == "app" or v.readonly, v.src, v.desc)
    for name, v in manifest.volumes.items()
  }
  run_units = _resolve_run_units(manifest, app, volumes)
  units = run_units.values()
  return AppSpec(
    app=app,
    manifest=manifest,
    run_units=run_units,
    # Route and port names are unique across units -- `_validate_routes`
    # rejected anything else before we got here.
    routes={name: route for unit in units for name, route in unit.routes.items()},
    ports={name: port for unit in units for name, port in unit.ports.items()},
    config=config,
    volumes=volumes,
    commands={
      name: AppCommand(name, entry.cmd, entry.run_unit, entry.desc)
      for name, entry in manifest.commands.items()
    },
    connections={
      name: connection_of(entry) for name, entry in manifest.connections.items()
    },
  )


def _resolve_run_units(
  manifest: Manifest, app: AppID, volumes: Mapping[str, AppVolume]
) -> Mapping[str, AppRunUnit]:
  version = manifest.app.version
  run_units = {}
  for unit, entry in manifest.run.items():
    check = entry.healthcheck
    if isinstance(check, str):
      check = [*entry.shell, check]
    routes = {
      name: AppRoute(
        name,
        unit,
        route.port_spec.host_port,
        route.port_spec.container_port,
        route.admin,
        route.scheme,
        route.desc,
      )
      for name, route in entry.routes.items()
    }
    ports = {
      name: AppPort(name, unit, *vars(port.port_spec).values(), port.desc)
      for name, port in entry.ports.items()
    }
    run_units[unit] = AppRunUnit(
      hostname=unit,
      image=entry.image,
      command=tuple(entry.cmd) if entry.cmd else None,
      # Placeholders in env stay as written; `make_compose_dict` substitutes
      # against the flat keyspace (config, routes.*, klso.*).
      environment={
        "KLSO_ID": app,
        "KLSO_VERSION": version,
        "KLSO_RUN_UNIT": unit,
        **{str(k): str(v) for k, v in entry.env.items()},
      },
      volumes={
        name: BoundVolume(volumes[name], guest_path)
        for name, guest_path in entry.volumes.items()
      },
      routes=routes,
      ports=ports,
      labels={
        KELSO_APP_ID_LABEL: app,
        KELSO_VERSION_LABEL: version,
        KELSO_RUN_UNIT_LABEL: unit,
      },
      restart=entry.restart,
      shell=tuple(entry.shell),
      healthcheck=tuple(check) if check is not None else None,
      connections=unit_connections(manifest, entry),
      compose_extra=entry.compose,
    )
  return run_units
