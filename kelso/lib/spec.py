"""An app's manifest. `AppSpec` is one, parsed and resolved for an app id.

The models are the TOML's own shape, and a manifest can set nothing but their
fields. What an entry cannot know from its own table -- its name, the unit it is
under, the app -- is stamped on after parsing, in `AppSpec._resolve`.
"""

import posixpath
import shlex
import tomllib
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, Self, get_args

from pydantic import (
  BaseModel,
  ConfigDict,
  Field,
  ValidationError,
  field_validator,
  model_validator,
)

from kelso.lib.apps import AppID
from kelso.lib.connections import CONN_KEY_PREFIX, MOUNT_KINDS, MountKind
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.kproxy import KPROXY_SERVICE, endpoint_name, forward_target
from kelso.lib.options import APP_OPTIONS
from kelso.lib.util import (
  KELSO_GUEST_DIR,
  KLSO_KEY_PREFIX,
  KLSO_KEYS,
  ROUTE_KEY_PREFIX,
  EnvTemplate,
  Identifier,
)

KELSO_APP_ID_LABEL = "kelso.app_id"
KELSO_RUN_UNIT_LABEL = "kelso.run_unit"
KELSO_VERSION_LABEL = "kelso.version"
KELSO_SUBDOMAIN_LABEL = "kelso.app_subdomain"

KELSO_CONFIG_ENV_PREFIX = "__KELSO_CONFIG_"

# The route name that maps to the bare app subdomain, not "<name>-<subdomain>".
PRIMARY_ROUTE_NAME = "main"

NetworkMode = Literal["open", "restrict", "ask", "watch", "host"]
NETWORK_MODES: tuple[str, ...] = get_args(NetworkMode)
# The modes that run an app behind kproxy, and kproxy's policy for unlisted hosts.
PROXIED_MODES = {"restrict": "deny", "ask": "ask", "watch": "allow"}
VolumeKind = Literal["app", "data", "temp", "bulk", "logs", "host"]

# Where a config value was declared: [config], [adv_config], or kelso's own
# app options. Front ends group fields by it.
ConfigSection = Literal["config", "advanced", "option"]


class ConfigError(ValueError):
  pass


class _Entry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # Its key in the manifest. Private, so that a manifest cannot set it.
  _name: str = ""

  @property
  def name(self) -> str:
    return self._name


class AppSection(BaseModel):
  model_config = ConfigDict(extra="forbid")

  app_id: str | None = None
  version: str
  network_mode: NetworkMode
  display_name: str = ""
  description: str = ""
  author: str = ""
  url: str = ""
  main: Identifier = "main"

  @field_validator("url")
  @classmethod
  def check_url(cls, value: str) -> str:
    # The web UI renders this as a link, so no javascript: and friends.
    if value and not value.startswith(("https://", "http://")):
      raise ValueError("must start with https:// or http://")
    return value


class VolumeEntry(_Entry):
  kind: VolumeKind
  src: str | None = None
  desc: str = ""
  readonly: bool = False

  @model_validator(mode="after")
  def check_src(self) -> Self:
    if self.src and self.kind != "app":
      raise ValueError("src: can only be set for app volumes")
    if self.src is not None:
      parts = self.src.split("/")
      if "\\" in self.src or any(part in ("", ".", "..") for part in parts):
        raise ValueError(
          f"src: {self.src!r} must be a path inside the bundle, like "
          '"ui" or "conf/app.toml": no leading or trailing /, and no . or .. parts'
        )
    return self

  @property
  def run_rel_path(self) -> str:
    return f"./volumes/{self.kind}/{self.name}"

  @property
  def in_bundle(self) -> str:
    return f"$app/{self.src or self.name}"


class ConfigEntry(_Entry):
  desc: str = ""
  default: str | None = None
  secret: bool = False

  _section: ConfigSection = "config"

  @property
  def section(self) -> ConfigSection:
    return self._section

  def has_default(self) -> bool:
    return not self.secret and self.default is not None

  def env_name(self) -> str:
    return f"{KELSO_CONFIG_ENV_PREFIX}_{self.name}"


@dataclass(frozen=True)
class PortSpec:
  host_port: int
  container_port: int
  proto: Literal["tcp", "udp"]

  @classmethod
  def parse(cls, value: str) -> Self:
    ports, _, proto = value.partition("/")
    port1, separator, port2 = ports.partition(":")

    if separator:
      if not port2:
        raise ValueError(f"port {value!r}: container port is required after ':'")
      host_port = _port_number(value, port1)
      container_port = _port_number(value, port2)
    else:
      host_port = -1
      container_port = _port_number(value, port1)

    if proto and proto not in ("tcp", "udp"):
      raise ValueError(f"port {value!r}: unknown proto {proto!r}; expected tcp, udp")

    return cls(host_port, container_port, proto or "tcp")


def _port_number(value: str, text: str) -> int:
  if not text.isdigit() or not (1 <= int(text) <= 65535):
    raise ValueError(f"port {value!r}: {text!r} is not a port number (1-65535)")
  return int(text)


class _PortEntry(_Entry):
  port: str

  _run_unit_name: str = ""

  @property
  def run_unit_name(self) -> str:
    return self._run_unit_name

  @cached_property
  def port_spec(self) -> PortSpec:
    return PortSpec.parse(self.port)

  @property
  def host_port(self) -> int:
    return self.port_spec.host_port

  @property
  def container_port(self) -> int:
    return self.port_spec.container_port

  @property
  def needs_allocation(self) -> bool:
    return self.host_port == -1


class RouteEntry(_PortEntry):
  admin: bool = False
  scheme: Literal["http", "https"] = "http"
  desc: str = ""

  @model_validator(mode="after")
  def check_port(self) -> Self:
    if "/" in self.port:
      raise ValueError(
        f"route port {self.port!r}: a route is HTTP; "
        "declare a tcp or udp port under [run.<unit>.ports]"
      )
    PortSpec.parse(self.port)
    return self

  def subdomain(self, app_subdomain: str) -> str:
    prefix = "" if self.name == PRIMARY_ROUTE_NAME else f"{self.name}-"
    return f"{prefix}{app_subdomain}"


class PortEntry(_PortEntry):
  desc: str = ""

  @model_validator(mode="after")
  def check_port(self) -> Self:
    PortSpec.parse(self.port)
    return self

  @property
  def proto(self) -> Literal["tcp", "udp"]:
    return self.port_spec.proto


# Compose service keys kelso generates itself; [run.<unit>.compose] may not
# shadow them -- those settings go through the dedicated manifest fields.
_COMPOSE_MANAGED_KEYS = frozenset(
  {
    "image",
    "hostname",
    "command",
    "environment",
    "volumes",
    "ports",
    "labels",
    "restart",
    "network_mode",
    "healthcheck",
  }
)

# Compose keys that pass through without a warning: they shape how a container
# runs, not what it can reach outside itself. Any other key is warned about.
_COMPOSE_ALLOWED_KEYS = frozenset(
  {
    # Lifecycle.
    "depends_on",
    "stop_grace_period",
    "stop_signal",
    "init",
    "pull_policy",
    "platform",
    "profiles",
    # Resources.
    "deploy",
    "cpus",
    "cpu_shares",
    "cpu_period",
    "cpu_quota",
    "mem_limit",
    "mem_reservation",
    "memswap_limit",
    "shm_size",
    "oom_score_adj",
    "pids_limit",
    "ulimits",
    # Process and filesystem, container-local.
    "user",
    "working_dir",
    "entrypoint",
    "read_only",
    "tmpfs",
    "tty",
    "stdin_open",
    # Naming and logging.
    "dns",
    "dns_search",
    "extra_hosts",
    "expose",
    "logging",
    "labels_file",
  }
)


class RunEntry(_Entry):
  image: str
  cmd: list[str] | None = None
  # Volume name -> where it is mounted in the container.
  volumes: dict[Identifier, str] = Field(default_factory=dict)
  # As written, placeholders and all. `AppSpec.unit_env` is what a container gets.
  env: dict[Identifier, str] = Field(default_factory=dict)
  routes: dict[Identifier, RouteEntry] = Field(default_factory=dict)
  ports: dict[Identifier, PortEntry] = Field(default_factory=dict)
  restart: Literal["yes", "no"] = "yes"
  # How kelso runs anything in this unit: `[*shell, script]`. The unit's commands
  # and its shell need it to exist in the image.
  shell: list[str] = Field(default_factory=lambda: ["/bin/sh", "-c"], min_length=1)
  # Run in the container to say it is healthy: a list as it is, a string by
  # `shell`. Kelso sets how often. Unset, the image's own healthcheck applies.
  healthcheck: str | list[str] | None = Field(default=None, min_length=1)
  # `[connections]` to give this unit beyond the ones its env references.
  # `AppSpec.unit_connections` is all of them.
  connections: list[Identifier] = Field(default_factory=list)
  # Escape hatch: copied verbatim into this unit's compose service for
  # anything kelso doesn't model (ulimits, mem_limit, ...).
  compose: dict[str, Any] = Field(default_factory=dict)

  @model_validator(mode="after")
  def check_compose_keys(self) -> Self:
    clashes = _COMPOSE_MANAGED_KEYS & self.compose.keys()
    if clashes:
      raise ValueError(
        "compose: kelso manages these service keys, set them via the "
        f"manifest fields instead: {', '.join(sorted(clashes))}"
      )
    return self

  @property
  def healthcheck_argv(self) -> list[str] | None:
    if isinstance(self.healthcheck, str):
      return [*self.shell, self.healthcheck]
    return self.healthcheck


class CommandEntry(_Entry):
  # Run by the unit's `shell`, with operator arguments added as typed.
  cmd: str
  run_unit: Identifier = "main"
  desc: str = ""


class _Connection(BaseModel):
  model_config = ConfigDict(extra="forbid")

  desc: str = ""


class MountEntry(_Connection):
  # The names in MOUNT_KINDS.
  kind: Literal["kelso.admin", "docker.admin"]

  @property
  def mount_kind(self) -> MountKind:
    return MOUNT_KINDS[self.kind]

  @property
  def property_names(self) -> tuple[str, ...]:
    return self.mount_kind.property_names


class WebEntry(_Connection):
  kind: Literal["web"]
  hosts: list[str] = Field(min_length=1)

  property_names: ClassVar[tuple[str, ...]] = ()


class HttpEntry(_Connection):
  kind: Literal["http"]
  # host:port, which may hold `${config}` references.
  address: str

  property_names: ClassVar[tuple[str, ...]] = ("host", "url")

  @staticmethod
  def properties(host: str) -> dict[str, str]:
    return {"host": host, "url": f"http://{host}"}


ConnectionEntry = Annotated[
  MountEntry | WebEntry | HttpEntry,
  Field(discriminator="kind"),
]


class CronEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # Five-field cron, in the host's local time.
  schedule: str
  # A [commands] entry; cron says when, the command says what.
  command: Identifier
  args: str = ""


@dataclass(frozen=True)
class ComposeWarning:
  run_unit: str
  options: dict[str, Any]


class AppSpec(BaseModel):
  """A parsed manifest, resolved for one app id. Made by `from_file`/`from_bytes`."""

  model_config = ConfigDict(extra="forbid")

  # Aliased where the manifest's table name means something else to callers:
  # `app` is the app id, and `config` is every config value, however declared.
  meta: AppSection = Field(alias="app")
  run_units: dict[Identifier, RunEntry] = Field(default_factory=dict, alias="run")
  basic_config: dict[Identifier, ConfigEntry] = Field(
    default_factory=dict, alias="config"
  )
  adv_config: dict[Identifier, ConfigEntry] = Field(default_factory=dict)
  volumes: dict[Identifier, VolumeEntry] = Field(default_factory=dict)
  commands: dict[Identifier, CommandEntry] = Field(default_factory=dict)
  cron: dict[Identifier, CronEntry] = Field(default_factory=dict)
  connections: dict[Identifier, ConnectionEntry] = Field(default_factory=dict)

  _app: AppID
  _config: dict[str, ConfigEntry]

  @classmethod
  def from_bytes(cls, data: bytes, app_id: AppID, source: Path) -> Self:
    try:
      spec = cls.model_validate(tomllib.loads(data.decode()))
    except UnicodeDecodeError as e:
      raise ConfigError(f"manifest {source}: not valid UTF-8") from e
    except tomllib.TOMLDecodeError as e:
      raise ConfigError(f"manifest {source}: not valid TOML") from e
    except ValidationError as e:
      raise ConfigError(_fmt_validation_error(e, source)) from e

    errors = _validate(app_id, spec)
    if errors:
      raise ConfigError(
        f"manifest {source}: not a valid manifest for {app_id}\n  "
        + "\n  ".join(errors)
      )
    spec._resolve(app_id)
    return spec

  @classmethod
  def from_file(cls, manifest_path: Path, app_id: AppID) -> Self:
    try:
      data = manifest_path.read_bytes()
    except OSError as e:
      raise ConfigError(f"cannot read manifest {manifest_path}: {e}") from e
    return cls.from_bytes(data, app_id, manifest_path)

  def _resolve(self, app: AppID) -> None:
    self._app = app
    # One flat namespace: `_validate_config` has refused a name in both sections.
    config: dict[str, ConfigEntry] = {}
    declared: dict[ConfigSection, dict[str, ConfigEntry]] = {
      "config": self.basic_config,
      "advanced": self.adv_config,
    }
    for section, entries in declared.items():
      for name, entry in entries.items():
        entry._name, entry._section = name, section
        if not entry.desc and name in APP_OPTIONS:
          entry.desc = APP_OPTIONS[name].desc
        config[name] = entry
    for name, option in APP_OPTIONS.items():
      if name not in config:
        config[name] = ConfigEntry(desc=option.desc, default=option.default(app))
        config[name]._name, config[name]._section = name, "option"
    self._config = config

    for name, volume in self.volumes.items():
      volume._name = name
      # A write to the bundle's own files would be discarded by the next `load`.
      if volume.kind == "app":
        volume.readonly = True
    for name, command in self.commands.items():
      command._name = name
    for unit_name, unit in self.run_units.items():
      unit._name = unit_name
      for name, entry in (*unit.routes.items(), *unit.ports.items()):
        entry._name, entry._run_unit_name = name, unit_name

  @property
  def app(self) -> AppID:
    return self._app

  @property
  def config(self) -> dict[str, ConfigEntry]:
    """`[config]`, `[adv_config]` and the app options a manifest left alone."""
    return self._config

  # Route and port names are unique across units: `_validate_routes` saw to it.
  @cached_property
  def routes(self) -> dict[str, RouteEntry]:
    return {n: r for unit in self.run_units.values() for n, r in unit.routes.items()}

  @cached_property
  def ports(self) -> dict[str, PortEntry]:
    return {n: p for unit in self.run_units.values() for n, p in unit.ports.items()}

  @property
  def network_connections(self) -> dict[str, WebEntry | HttpEntry]:
    return {
      name: conn
      for name, conn in self.connections.items()
      if not isinstance(conn, MountEntry)
    }

  def unit_env(self, unit: RunEntry) -> dict[str, str]:
    return {
      "KLSO_ID": self.app,
      "KLSO_VERSION": self.version,
      "KLSO_RUN_UNIT": unit.name,
      **unit.env,
    }

  def unit_labels(
    self, unit: RunEntry, app_label: str = KELSO_APP_ID_LABEL
  ) -> dict[str, str]:
    return {
      app_label: self.app,
      KELSO_VERSION_LABEL: self.version,
      KELSO_RUN_UNIT_LABEL: unit.name,
    }

  def unit_connections(self, unit: RunEntry) -> tuple[str, ...]:
    """The `[connections]` a unit lists or its env references.

    A mounted kind is mounted only into these units; a network kind is app-wide.
    """
    found = set(unit.connections) | {
      ref.removeprefix(CONN_KEY_PREFIX).split(".")[0]
      for value in unit.env.values()
      for ref in EnvTemplate(value).get_identifiers()
      if ref.startswith(CONN_KEY_PREFIX)
    }
    return tuple(name for name in self.connections if name in found)

  @property
  def one_shots(self) -> frozenset[str]:
    return frozenset(n for n, unit in self.run_units.items() if unit.restart == "no")

  @property
  def compose_warnings(self) -> tuple[ComposeWarning, ...]:
    warnings = []
    for unit_name, unit in self.run_units.items():
      options = {
        k: unit.compose[k]
        for k in sorted(unit.compose)
        if k not in _COMPOSE_ALLOWED_KEYS
      }
      if options:
        warnings.append(ComposeWarning(run_unit=unit_name, options=options))
    return tuple(warnings)

  @property
  def version(self) -> str:
    return self.meta.version

  @property
  def display_name(self) -> str:
    return self.meta.display_name

  @property
  def description(self) -> str:
    return self.meta.description

  @property
  def author(self) -> str:
    return self.meta.author

  @property
  def url(self) -> str:
    return self.meta.url

  @property
  def network_mode(self) -> str:
    return self.meta.network_mode


def _fmt_validation_error(e: ValidationError, source: Path) -> str:
  lines = [f"manifest {source}: {e.error_count()} validation error(s)"]
  for err in e.errors():
    loc = ".".join(str(p) for p in err["loc"]) or "<root>"
    if err["type"] == "missing" and loc == "app.network_mode":
      lines.append(
        f'  {loc}: required. One of "open", "restrict", "ask", "watch" or "host";'
        ' docs/manifest.md, "Network modes", says what each lets the app reach'
      )
      continue
    msg = err["msg"]
    got = err.get("input")
    got_str = f" (got: {got!r})" if got is not None else ""
    lines.append(f"  {loc}: {msg}{got_str}")
  return "\n".join(lines)


def _validate(app: AppID, spec: AppSpec) -> list[str]:
  errors: list[str] = []

  if spec.meta.app_id is not None and spec.meta.app_id != app:
    errors.append(f"[app]: app_id {spec.meta.app_id!r} does not match app_id {app!r}")

  if spec.meta.main not in spec.run_units:
    errors.append(f"[app]: main container ({spec.meta.main}) not found in [run]")

  errors.extend(_validate_config(spec))
  errors.extend(_validate_volumes(spec))
  errors.extend(_validate_run_volumes(spec))
  errors.extend(_validate_routes(spec))
  errors.extend(_validate_env_refs(spec))
  errors.extend(_validate_commands(spec))
  errors.extend(_validate_cron(spec))
  errors.extend(_validate_network(spec))
  errors.extend(
    f"[run.{unit_name}]: connection {name!r} is not declared in [connections]"
    for unit_name, unit in spec.run_units.items()
    for name in unit.connections
    if name not in spec.connections
  )
  return errors


# Compose keys kelso sets for an app behind kproxy. Any app but a host one can be
# put behind it with `kelso config <app> network.mode=...`, so they are reserved for all of them.
_PROXIED_COMPOSE_KEYS = frozenset({"dns", "networks"})


def _validate_network(spec: AppSpec) -> list[str]:
  errors: list[str] = []
  for name, entry in spec.network_connections.items():
    where = f"[connections.{name}]"
    if isinstance(entry, HttpEntry):
      errors.extend(f"{where}: {e}" for e in _http_errors(name, entry, spec))
      continue
    for host in entry.hosts:
      try:
        endpoint_name(host)
      except ValueError as e:
        errors.append(f"{where}: {e}")
  if spec.meta.network_mode == "host":
    if spec.network_connections:
      errors.append(
        "[connections]: network_mode 'host' can't limit outbound traffic; "
        "use network_mode = 'restrict'"
      )
    return errors
  if KPROXY_SERVICE in spec.run_units:
    errors.append(
      f"[run.{KPROXY_SERVICE}]: kelso uses that name for the proxy an app can "
      "be run behind; rename the unit"
    )
  for unit_name, unit in spec.run_units.items():
    clashes = _PROXIED_COMPOSE_KEYS & unit.compose.keys()
    if clashes:
      errors.append(
        f"[run.{unit_name}.compose]: kelso manages {', '.join(sorted(clashes))}"
      )
  return errors


def _http_errors(name: str, entry: HttpEntry, spec: AppSpec) -> list[str]:
  errors = []
  try:
    endpoint_name(name)
  except ValueError as e:
    errors.append(str(e))
  if name in spec.run_units:
    errors.append(
      f"a run unit is also called {name!r}, and docker answers that name with "
      "the unit's container; rename one of them"
    )
  config = {**spec.basic_config, **spec.adv_config}
  target = entry.address
  refs = EnvTemplate(target).get_identifiers()
  unknown = sorted(set(refs) - config.keys())
  secret = sorted(ref for ref in refs if ref in config and config[ref].secret)
  if secret:
    errors.append(
      f"address references {', '.join(f'${{{r}}}' for r in secret)}, which is "
      "secret; an address is shown in receipts and written to kproxy's rules"
    )
  if unknown:
    errors.append(
      f"address references {', '.join(f'${{{r}}}' for r in unknown)}, "
      "which is not in [config] or [adv_config]"
    )
  elif not refs:
    try:
      forward_target(target)
    except ValueError as e:
      errors.append(str(e))
  return errors


def _validate_config(spec: AppSpec) -> list[str]:
  errors = [
    f"[adv_config]: {name} is already declared in [config]; "
    f"move it to one section or the other"
    for name in sorted(spec.basic_config.keys() & spec.adv_config.keys())
  ]
  for section, entries in (
    ("config", spec.basic_config),
    ("adv_config", spec.adv_config),
  ):
    for name, entry in entries.items():
      option = APP_OPTIONS.get(name)
      if option is None:
        continue
      if entry.secret:
        errors.append(f"[{section}]: {name} is an app option and cannot be secret")
      elif entry.default is not None:
        try:
          option.validate(entry.default)
        except ValueError as error:
          errors.append(f"[{section}]: default for {error}")
  return errors


def _validate_commands(spec: AppSpec) -> list[str]:
  errors: list[str] = []
  for name, entry in spec.commands.items():
    if entry.run_unit not in spec.run_units:
      errors.append(
        f"[commands.{name}]: run_unit {entry.run_unit!r} is not declared in [run]"
      )
  return errors


def _validate_cron(spec: AppSpec) -> list[str]:
  errors: list[str] = []
  for name, entry in spec.cron.items():
    if entry.command not in spec.commands:
      errors.append(
        f"[cron.{name}]: command {entry.command!r} is not declared in [commands]"
      )
    try:
      CronSchedule.parse(entry.schedule).next_after(datetime(2000, 1, 1))
    except ValueError as e:
      errors.append(f"[cron.{name}]: {e}")
    try:
      shlex.split(entry.args)
    except ValueError as e:
      errors.append(f"[cron.{name}]: args do not parse: {e}")
  return errors


def _validate_env_refs(spec: AppSpec) -> list[str]:
  known = set(spec.basic_config) | set(spec.adv_config) | set(APP_OPTIONS)
  known.update(
    f"{ROUTE_KEY_PREFIX}{name}"
    for unit in spec.run_units.values()
    for name in unit.routes
  )
  known.update(f"{KLSO_KEY_PREFIX}{key}" for key in KLSO_KEYS)

  known.update(
    f"{CONN_KEY_PREFIX}{name}.{prop}"
    for name, entry in spec.connections.items()
    for prop in entry.property_names
  )

  errors: list[str] = []
  for unit_name, unit in spec.run_units.items():
    for var, value in unit.env.items():
      for ref in sorted(EnvTemplate(value).get_identifiers()):
        if ref in known:
          continue
        where = f"[run.{unit_name}.env]: {var} references ${{{ref}}}"
        conn = ref.removeprefix(CONN_KEY_PREFIX).split(".")[0]
        if ref.startswith(CONN_KEY_PREFIX) and conn not in spec.connections:
          errors.append(f"{where}, but no connection {conn!r} is declared")
        elif "." not in ref:
          errors.append(f"{where}, which is not declared in [config] or [adv_config]")
        else:
          errors.append(f"{where}, which is not a known substitution")
  return errors


def _validate_volumes(spec: AppSpec) -> list[str]:
  errors: list[str] = []
  for name, volume in spec.volumes.items():
    if (
      volume.kind == "app"
      and "readonly" in volume.model_fields_set
      and not volume.readonly
    ):
      errors.append(
        f"[volumes.{name}]: app volumes are always mounted read-only; "
        "remove `readonly = false`"
      )
  return errors


def _validate_run_volumes(spec: AppSpec) -> list[str]:
  errors: list[str] = []
  for unit_name, unit in spec.run_units.items():
    for volume_name, guest_path in unit.volumes.items():
      if volume_name not in spec.volumes:
        errors.append(
          f"[run.{unit_name}.volumes]: volume {volume_name!r} is not declared "
          "in [volumes]"
        )
      target = posixpath.normpath(guest_path)
      if target == KELSO_GUEST_DIR or target.startswith(f"{KELSO_GUEST_DIR}/"):
        errors.append(
          f"[run.{unit_name}.volumes]: {volume_name} is mounted at {guest_path}, "
          f"but {KELSO_GUEST_DIR} is reserved for kelso; mount it somewhere else"
        )
  return errors


def _validate_routes(spec: AppSpec) -> list[str]:
  errors: list[str] = []

  # Route and port names are app-level identifiers, unique across run units and
  # each other: each names a host port, and a route also a subdomain label.
  owners: dict[str, list[str]] = {}
  for unit_name, unit in spec.run_units.items():
    for name in unit.routes:
      owners.setdefault(name, []).append(f"[run.{unit_name}.routes]")
    for name in unit.ports:
      owners.setdefault(name, []).append(f"[run.{unit_name}.ports]")
  for name, where in owners.items():
    if len(where) > 1:
      errors.append(f"[run]: {name!r} is declared more than once: " + ", ".join(where))

  if spec.meta.network_mode == "host" and any(
    unit.routes or unit.ports for unit in spec.run_units.values()
  ):
    errors.append("[run]: network_mode 'host' forbids [run.*.routes] and [run.*.ports]")

  return errors
