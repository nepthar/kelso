from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from kelso.lib.apps import AppID
from kelso.lib.connections import Connection
from kelso.lib.manifest import (
  ConfigError,
  Manifest,
  PortType,
  RunEntry,
  Scheme,
  SignInEntry,
  connection_of,
  parse_manifest,
  unit_connections,
  unlisted_compose_options,
)
from kelso.lib.options import APP_OPTIONS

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

  @property
  def optional_secret(self) -> bool:
    """A secret that may stay unset: `default = ""`."""
    return self.secret and self.default == ""

  @property
  def generated(self) -> bool:
    """A secret kelso makes once, at load, from the recipe in `default`."""
    return self.secret and bool(self.default)

  def env_name(self) -> str:
    return f"{KELSO_CONFIG_ENV_PREFIX}_{self.name}"

  def __str__(self) -> str:
    return f"{self.name} ({'secret' if self.secret else 'config'})"

  def __repr__(self) -> str:
    return (
      f"AppConfig(name={self.name}, secret={self.secret}, "
      f"default={self.default}, section={self.section})"
    )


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
  scheme: Scheme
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
  type: PortType | None = None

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
  mem_limit: str | None
  cpus: float | None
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

  @property
  def one_shots(self) -> frozenset[str]:
    return frozenset(n for n, unit in self.run_units.items() if unit.restart == "no")

  @property
  def compose_warnings(self) -> tuple[ComposeWarning, ...]:
    warnings = []
    for unit_name, unit in self.run_units.items():
      options = unlisted_compose_options(unit.compose_extra)
      if options:
        warnings.append(ComposeWarning(run_unit=unit_name, options=options))
    return tuple(warnings)

  @property
  def version(self) -> str:
    return self.manifest.app.version

  @property
  def display_name(self) -> str:
    return self.manifest.app.display_name

  @property
  def description(self) -> str:
    return self.manifest.app.description

  @property
  def author(self) -> str:
    return self.manifest.app.author

  @property
  def url(self) -> str:
    return self.manifest.app.url

  @property
  def network_mode(self) -> str:
    return self.manifest.app.network_mode

  @property
  def run_group(self) -> str:
    return self.manifest.app.run_group

  @property
  def sign_in(self) -> SignInEntry | None:
    return self.manifest.sign_in


def _build(manifest: Manifest, app: AppID) -> AppSpec:
  # One flat namespace: `_validate_config` has already refused a name in both
  # sections. A manifest entry shadows the app option of the same name, keeping
  # the option's description if it gives none.
  config = {
    name: AppConfig(
      name,
      entry.secret,
      entry.default,
      entry.desc or (APP_OPTIONS[name].desc if name in APP_OPTIONS else ""),
      section,
    )
    for section, entries in (
      ("config", manifest.config),
      ("advanced", manifest.adv_config),
    )
    for name, entry in entries.items()
  }
  defaults = {"run_group": manifest.app.run_group}
  for name, option in APP_OPTIONS.items():
    default = defaults.get(name) or option.default(app)
    config.setdefault(name, AppConfig(name, False, default, option.desc, "option"))
  # `app` volumes are always read-only: a write would be silently discarded by
  # the next `load`.
  volumes = {
    name: AppVolume(
      name, v.kind, True if v.kind == "app" else v.readonly, v.src, v.desc
    )
    for name, v in manifest.volumes.items()
  }
  run_units = _resolve_run_units(manifest, app, volumes)
  commands = {
    name: AppCommand(
      name=name,
      cmd=entry.cmd,
      run_unit=entry.run_unit,
      desc=entry.desc,
    )
    for name, entry in manifest.commands.items()
  }

  return AppSpec(
    app=app,
    manifest=manifest,
    run_units=run_units,
    # Route and port names are unique across units -- `_validate_routes`
    # rejected anything else before we got here.
    routes={
      name: route for unit in run_units.values() for name, route in unit.routes.items()
    },
    ports={
      name: port for unit in run_units.values() for name, port in unit.ports.items()
    },
    config=config,
    volumes=volumes,
    commands=commands,
    connections={
      name: connection_of(entry) for name, entry in manifest.connections.items()
    },
  )


def _healthcheck_argv(run_entry: RunEntry) -> tuple[str, ...] | None:
  check = run_entry.healthcheck
  if check is None:
    return None
  if isinstance(check, str):
    return (*run_entry.shell, check)
  return tuple(check)


def _resolve_run_units(
  manifest: Manifest,
  app: AppID,
  volumes: Mapping[str, AppVolume],
) -> Mapping[str, AppRunUnit]:
  run_units = {}

  for run_unit_name, run_entry in manifest.run.items():
    # Placeholders in env stay as written; `make_compose_dict` substitutes
    # against the flat keyspace (config, routes.*, klso.*).
    run_env = {
      "KLSO_ID": app,
      "KLSO_VERSION": manifest.app.version,
      "KLSO_RUN_UNIT": run_unit_name,
      **{str(k): str(v) for k, v in run_entry.env.items()},
    }

    run_units[run_unit_name] = AppRunUnit(
      hostname=run_unit_name,
      image=run_entry.image,
      command=tuple(run_entry.cmd) if run_entry.cmd else None,
      environment=run_env,
      volumes={
        name: BoundVolume(volumes[name], guest_path)
        for name, guest_path in run_entry.volumes.items()
      },
      routes={
        name: AppRoute(
          route_name=name,
          run_unit_name=run_unit_name,
          host_port=route.port_spec.host_port,
          container_port=route.port_spec.container_port,
          admin=route.admin,
          scheme=route.scheme,
          desc=route.desc,
        )
        for name, route in run_entry.routes.items()
      },
      ports={
        name: AppPort(
          name=name,
          run_unit_name=run_unit_name,
          host_port=port.port_spec.host_port,
          container_port=port.port_spec.container_port,
          proto=port.port_spec.proto,
          desc=port.desc,
          type=port.type,
        )
        for name, port in run_entry.ports.items()
      },
      labels={
        KELSO_APP_ID_LABEL: app,
        KELSO_VERSION_LABEL: manifest.app.version,
        KELSO_RUN_UNIT_LABEL: run_unit_name,
      },
      restart=run_entry.restart,
      shell=tuple(run_entry.shell),
      healthcheck=_healthcheck_argv(run_entry),
      connections=unit_connections(manifest, run_entry),
      mem_limit=run_entry.mem_limit,
      cpus=run_entry.cpus,
      compose_extra=run_entry.compose,
    )

  return run_units
