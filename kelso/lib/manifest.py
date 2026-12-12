import posixpath
import re
import shlex
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, Self, get_args

from pydantic import (
  BaseModel,
  ConfigDict,
  Field,
  ValidationError,
  field_validator,
  model_validator,
)

from kelso.lib.apps import AppID
from kelso.lib.connections import (
  CONN_KEY_PREFIX,
  MOUNT_KINDS,
  Connection,
  HttpConnection,
  MountConnection,
  WebConnection,
)
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.kproxy import KPROXY_SERVICE, endpoint_name, forward_target
from kelso.lib.options import APP_OPTIONS, DEFAULT_RUN_GROUP, RunGroup
from kelso.lib.util import (
  KELSO_GUEST_DIR,
  KLSO_KEY_PREFIX,
  KLSO_KEYS,
  ROUTE_KEY_PREFIX,
  EnvTemplate,
  Identifier,
)

NetworkMode = Literal["open", "restrict", "ask", "watch", "host"]
NETWORK_MODES: tuple[str, ...] = get_args(NetworkMode)
PROXIED_MODES = {"restrict": "deny", "ask": "ask", "watch": "allow"}
VolumeKind = Literal["app", "data", "temp", "bulk", "logs", "host"]
SIGN_IN_SECRET = "sign_in_secret"
SIGN_IN_SECRET_ENV = "KLSO_SIGN_IN_SECRET"


class ConfigError(ValueError):
  pass


class AppSection(BaseModel):
  model_config = ConfigDict(extra="forbid")

  app_id: str | None = None
  version: str
  network_mode: NetworkMode
  run_group: RunGroup = DEFAULT_RUN_GROUP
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


class VolumeEntry(BaseModel):
  model_config = ConfigDict(extra="forbid", populate_by_name=True)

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


class ConfigEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  desc: str = ""
  default: str | None = None
  secret: bool = False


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


class Scheme(StrEnum):
  HTTP = "http"
  HTTPS = "https"


class RouteEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")
  port: str
  admin: bool = False
  scheme: Scheme = Scheme.HTTP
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

  @property
  def port_spec(self) -> PortSpec:
    return PortSpec.parse(self.port)


class PortType(StrEnum):
  PROMETHEUS = "prometheus"
  SIGN_IN = "sign_in"


class PortEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")
  port: str
  type: PortType | None = None
  desc: str = ""

  @model_validator(mode="after")
  def check_port(self) -> Self:
    spec = PortSpec.parse(self.port)
    if self.type is not None and spec.proto != "tcp":
      raise ValueError(f"port {self.port!r}: a {self.type} port is TCP")
    return self

  @property
  def port_spec(self) -> PortSpec:
    return PortSpec.parse(self.port)


# [run.<unit>.compose] may not shadow these.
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
    "mem_limit",
    "cpus",
  }
)

# Compose keys that pass through without a warning: they shape how a container
# runs, not what it can reach outside itself. Any other key is warned about.
_COMPOSE_ALLOWED_KEYS = frozenset(
  {
    "depends_on",
    "stop_grace_period",
    "stop_signal",
    "init",
    "pull_policy",
    "platform",
    "profiles",
    "deploy",
    "cpu_shares",
    "cpu_period",
    "cpu_quota",
    "mem_reservation",
    "memswap_limit",
    "shm_size",
    "oom_score_adj",
    "pids_limit",
    "ulimits",
    "user",
    "working_dir",
    "entrypoint",
    "read_only",
    "tmpfs",
    "tty",
    "stdin_open",
    "dns",
    "dns_search",
    "extra_hosts",
    "expose",
    "logging",
    "labels_file",
  }
)


def unlisted_compose_options(compose: Mapping[str, Any]) -> dict[str, Any]:
  return {k: compose[k] for k in sorted(compose) if k not in _COMPOSE_ALLOWED_KEYS}


_MEM_LIMIT = r"^[1-9][0-9]*(b|k|m|g|kb|mb|gb)$"


class RunEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  image: str
  cmd: list[str] | None = None
  volumes: dict[Identifier, str] = Field(default_factory=dict)
  env: dict[Identifier, str] = Field(default_factory=dict)
  routes: dict[Identifier, RouteEntry] = Field(default_factory=dict)
  ports: dict[Identifier, PortEntry] = Field(default_factory=dict)
  restart: Literal["yes", "no"] = "yes"
  shell: list[str] = Field(default_factory=lambda: ["/bin/sh", "-c"], min_length=1)
  # Unset, the image's own healthcheck applies.
  healthcheck: str | list[str] | None = Field(default=None, min_length=1)
  connections: list[Identifier] = Field(default_factory=list)
  mem_limit: str | None = Field(default=None, pattern=_MEM_LIMIT)
  cpus: float | None = Field(default=None, gt=0)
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


class CommandEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  cmd: str
  run_unit: Identifier = "main"
  desc: str = ""


class _Connection(BaseModel):
  model_config = ConfigDict(extra="forbid")

  desc: str = ""


class MountEntry(_Connection):
  kind: Literal["kelso.admin", "kelso.sign_in", "kelso.app", "docker.admin"]


class WebEntry(_Connection):
  kind: Literal["web"]
  hosts: list[str] = Field(min_length=1)


class HttpEntry(_Connection):
  kind: Literal["http"]
  address: str


ConnectionEntry = Annotated[
  MountEntry | WebEntry | HttpEntry,
  Field(discriminator="kind"),
]


def connection_of(entry: MountEntry | WebEntry | HttpEntry) -> Connection:
  if isinstance(entry, WebEntry):
    return WebConnection(tuple(entry.hosts))
  if isinstance(entry, HttpEntry):
    return HttpConnection(entry.address)
  return MountConnection(MOUNT_KINDS[entry.kind])


class CronEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # Five-field cron, in the host's local time.
  schedule: str
  command: Identifier
  args: str = ""


SignInLevel = Literal["header", "session"]
_HEADER_NAME = r"^[A-Za-z0-9][A-Za-z0-9-]*$"
HeaderName = Annotated[str, Field(pattern=_HEADER_NAME)]


class SignInEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # None still leaves `open_paths` open.
  level: SignInLevel | None = None
  user_header: HeaderName | None = None
  command: Identifier | None = None
  service: Identifier | None = None
  # Values may reference secrets.
  headers: dict[HeaderName, str] = Field(default_factory=dict)
  accounts: list[str] = Field(default_factory=list)
  entry_path: str | None = None
  open_paths: list[str] = Field(default_factory=list)

  @property
  def config_refs(self) -> tuple[str, ...]:
    return tuple(
      sorted(
        {
          ref
          for value in self.headers.values()
          for ref in EnvTemplate(value).get_identifiers()
        }
      )
    )


class Manifest(BaseModel):
  model_config = ConfigDict(extra="forbid")

  app: AppSection

  run: dict[Identifier, RunEntry] = Field(default_factory=dict)
  config: dict[Identifier, ConfigEntry] = Field(default_factory=dict)
  adv_config: dict[Identifier, ConfigEntry] = Field(default_factory=dict)
  volumes: dict[Identifier, VolumeEntry] = Field(default_factory=dict)
  commands: dict[Identifier, CommandEntry] = Field(default_factory=dict)
  cron: dict[Identifier, CronEntry] = Field(default_factory=dict)
  connections: dict[Identifier, ConnectionEntry] = Field(default_factory=dict)
  sign_in: SignInEntry | None = None


def parse_manifest(data: bytes, app: AppID, source: Path) -> Manifest:
  try:
    manifest = Manifest.model_validate(tomllib.loads(data.decode()))
  except UnicodeDecodeError as e:
    raise ConfigError(f"manifest {source}: not valid UTF-8") from e
  except tomllib.TOMLDecodeError as e:
    raise ConfigError(f"manifest {source}: not valid TOML") from e
  except ValidationError as e:
    raise ConfigError(_fmt_validation_error(e, source)) from e

  errors = _validate_manifest(app, manifest)
  if errors:
    raise ConfigError(
      f"manifest {source}: not a valid manifest for {app}\n  " + "\n  ".join(errors)
    )
  return manifest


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


def _validate_manifest(app: AppID, manifest: Manifest) -> list[str]:
  errors: list[str] = []

  if manifest.app.app_id is not None and manifest.app.app_id != app:
    errors.append(
      f"[app]: app_id {manifest.app.app_id!r} does not match app_id {app!r}"
    )

  main_run_unit = manifest.app.main
  if main_run_unit not in manifest.run:
    errors.append(f"[app]: main container ({main_run_unit}) not found in [run]")

  for port_type in PortType:
    typed = _typed_ports(manifest, port_type)
    if len(typed) > 1:
      where = ", ".join(f"[run.{unit}.ports.{name}]" for unit, name, _ in typed)
      errors.append(f"{where}: an app has one {port_type} port at most")

  errors.extend(_validate_config(manifest))
  errors.extend(_validate_volumes(manifest))
  errors.extend(_validate_run_volumes(manifest))
  errors.extend(_validate_routes(manifest))
  errors.extend(_validate_env_refs(manifest))
  errors.extend(_validate_commands(manifest))
  errors.extend(_validate_cron(manifest))
  errors.extend(_validate_network(manifest))
  errors.extend(_validate_sign_in(manifest))
  errors.extend(
    f"[run.{unit_name}]: connection {name!r} is not declared in [connections]"
    for unit_name, run_entry in manifest.run.items()
    for name in run_entry.connections
    if name not in manifest.connections
  )
  return errors


# Reserved for every app: `kelso config` can put any non-host app behind kproxy.
_PROXIED_COMPOSE_KEYS = frozenset({"dns", "networks"})


def _validate_network(manifest: Manifest) -> list[str]:
  errors: list[str] = []
  mode = manifest.app.network_mode
  network = False
  for name, entry in manifest.connections.items():
    if isinstance(entry, MountEntry):
      continue
    network = True
    where = f"[connections.{name}]"
    if isinstance(entry, HttpEntry):
      errors.extend(f"{where}: {e}" for e in _http_errors(name, entry, manifest))
      continue
    for host in entry.hosts:
      try:
        endpoint_name(host)
      except ValueError as e:
        errors.append(f"{where}: {e}")
  if mode == "host":
    if network:
      errors.append(
        "[connections]: network_mode 'host' can't limit outbound traffic; "
        "use network_mode = 'restrict'"
      )
    return errors
  if KPROXY_SERVICE in manifest.run:
    errors.append(
      f"[run.{KPROXY_SERVICE}]: kelso uses that name for the proxy an app can "
      "be run behind; rename the unit"
    )
  for unit_name, run_entry in manifest.run.items():
    clashes = _PROXIED_COMPOSE_KEYS & run_entry.compose.keys()
    if clashes:
      errors.append(
        f"[run.{unit_name}.compose]: kelso manages {', '.join(sorted(clashes))}"
      )
  return errors


def _http_errors(name: str, entry: HttpEntry, manifest: Manifest) -> list[str]:
  errors = []
  try:
    endpoint_name(name)
  except ValueError as e:
    errors.append(str(e))
  if name in manifest.run:
    errors.append(
      f"a run unit is also called {name!r}, and docker answers that name with "
      "the unit's container; rename one of them"
    )
  config = {**manifest.config, **manifest.adv_config}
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


def _validate_config(manifest: Manifest) -> list[str]:
  errors = [
    f"[adv_config]: {name} is already declared in [config]; "
    f"move it to one section or the other"
    for name in sorted(manifest.config.keys() & manifest.adv_config.keys())
  ]
  errors.extend(
    f"[{section}]: {SIGN_IN_SECRET} is the name kelso gives a sign-in service's "
    "secret; rename it"
    for section, entries in (
      ("config", manifest.config),
      ("adv_config", manifest.adv_config),
    )
    if SIGN_IN_SECRET in entries
  )
  for section, entries in (
    ("config", manifest.config),
    ("adv_config", manifest.adv_config),
  ):
    for name, entry in entries.items():
      option = APP_OPTIONS.get(name)
      if option is None:
        continue
      if name == "run_group":
        errors.append(f"[{section}]: run_group is set on [app], not here")
      elif entry.secret:
        errors.append(f"[{section}]: {name} is an app option and cannot be secret")
      elif entry.default is not None:
        try:
          option.validate(entry.default)
        except ValueError as error:
          errors.append(f"[{section}]: default for {error}")
  return errors


def _typed_ports(
  manifest: Manifest, port_type: PortType
) -> list[tuple[str, str, PortEntry]]:
  return [
    (unit, name, port)
    for unit, entry in manifest.run.items()
    for name, port in entry.ports.items()
    if port.type == port_type
  ]


def _validate_sign_in(manifest: Manifest) -> list[str]:
  sign_in = manifest.sign_in
  service = sign_in.service if sign_in is not None else None
  sign_in_ports = _typed_ports(manifest, PortType.SIGN_IN)
  errors = [
    f'[run.{unit}.ports.{name}]: a port of type = "sign_in" belongs to the unit '
    "[sign_in] service names"
    for unit, name, _ in sign_in_ports
    if unit != service
  ]
  for unit, name, port in sign_in_ports:
    entry = manifest.run[unit]
    number = port.port_spec.container_port
    shared = [
      f"routes.{other}"
      for other, route in entry.routes.items()
      if route.port_spec.container_port == number
    ] + [
      f"ports.{other}"
      for other, used in entry.ports.items()
      if other != name
      and used.port_spec.container_port == number
      and used.port_spec.proto == "tcp"
    ]
    errors.extend(
      f"[run.{unit}.ports.{name}]: container port {number} is also "
      f"[run.{unit}.{other}]; a sign_in port answers nothing else"
      for other in shared
    )
  errors.extend(
    f"[run.{unit}.env]: {SIGN_IN_SECRET_ENV} is set by kelso for a sign-in "
    "service; remove it"
    for unit, entry in manifest.run.items()
    if SIGN_IN_SECRET_ENV in entry.env
  )
  if sign_in is None:
    return errors
  if sign_in.level is None:
    if not sign_in.open_paths:
      errors.append("[sign_in]: needs a level, or open_paths alone")
    errors.extend(
      f"[sign_in]: {name} needs a level"
      for name in (
        "user_header",
        "headers",
        "entry_path",
        "command",
        "service",
        "accounts",
      )
      if getattr(sign_in, name)
    )
  elif sign_in.level == "header":
    if sign_in.user_header is None:
      errors.append('[sign_in]: level "header" needs user_header')
    errors.extend(
      f'[sign_in]: {name} is only for level "session"'
      for name in ("command", "service")
      if getattr(sign_in, name) is not None
    )
  else:
    if sign_in.command is not None and sign_in.service is not None:
      errors.append("[sign_in]: give command or service, not both")
    elif sign_in.command is not None:
      if sign_in.command not in manifest.commands:
        errors.append(
          f"[sign_in]: command {sign_in.command!r} is not declared in [commands]"
        )
    elif sign_in.service is not None:
      if all(unit != sign_in.service for unit, _, _ in sign_in_ports):
        errors.append(
          f"[sign_in]: service {sign_in.service!r} is not a [run] unit with a "
          'port of type = "sign_in"'
        )
    else:
      errors.append(
        '[sign_in]: level "session" needs command, a [commands] entry, or '
        'service, a [run] unit with a port of type = "sign_in"'
      )
    errors.extend(
      f'[sign_in]: {name} is only for level "header"'
      for name in ("user_header", "headers", "entry_path")
      if getattr(sign_in, name)
    )
  if sign_in.entry_path is not None:
    if (
      not sign_in.entry_path.startswith("/")
      or sign_in.entry_path.startswith("//")
      or "\r" in sign_in.entry_path
      or "\n" in sign_in.entry_path
    ):
      errors.append("[sign_in]: entry_path must be a path starting with a single /")
    errors.extend(
      f"[sign_in]: entry_path references ${{{ref}}}; it can only use ${{return_path}}"
      for ref in sorted(EnvTemplate(sign_in.entry_path).get_identifiers())
      if ref != "return_path"
    )
  errors.extend(_open_path_errors(sign_in.open_paths))
  config = manifest.config.keys() | manifest.adv_config.keys()
  errors.extend(
    f"[sign_in]: headers references ${{{ref}}}, which is not declared in "
    "[config] or [adv_config]"
    for ref in sign_in.config_refs
    if ref not in config
  )
  return errors


_OPEN_PATH = re.compile(r"(/[A-Za-z0-9._~!$&'()+,=:@-]+)+/?")


def _open_path_errors(paths: list[str]) -> list[str]:
  errors = []
  for path in paths:
    if path.strip("/") == "":
      errors.append(
        f"[sign_in]: open_paths cannot hold {path!r}, which leaves the whole app "
        "open; an operator who wants that turns the app's sign-in off in their "
        "gateway"
      )
    elif not _OPEN_PATH.fullmatch(path) or any(
      part in (".", "..") for part in path.split("/")
    ):
      errors.append(
        f"[sign_in]: open_paths entry {path!r} must be a path prefix such as "
        '"/api/": no //, . or .. segments, and no %, ;, ?, #, *, \\ or spaces'
      )
  return errors


def _validate_commands(manifest: Manifest) -> list[str]:
  errors: list[str] = []
  for name, entry in manifest.commands.items():
    if entry.run_unit not in manifest.run:
      errors.append(
        f"[commands.{name}]: run_unit {entry.run_unit!r} is not declared in [run]"
      )
  return errors


def _validate_cron(manifest: Manifest) -> list[str]:
  errors: list[str] = []
  for name, entry in manifest.cron.items():
    if entry.command not in manifest.commands:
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


def unit_connections(manifest: Manifest, run_entry: RunEntry) -> tuple[str, ...]:
  found = set(run_entry.connections) | {
    ref.removeprefix(CONN_KEY_PREFIX).split(".")[0]
    for value in run_entry.env.values()
    for ref in EnvTemplate(value).get_identifiers()
    if ref.startswith(CONN_KEY_PREFIX)
  }
  return tuple(name for name in manifest.connections if name in found)


def _validate_env_refs(manifest: Manifest) -> list[str]:
  known = set(manifest.config) | set(manifest.adv_config) | set(APP_OPTIONS)
  known.update(
    f"{ROUTE_KEY_PREFIX}{name}"
    for run_entry in manifest.run.values()
    for name in run_entry.routes
  )
  known.update(f"{KLSO_KEY_PREFIX}{key}" for key in KLSO_KEYS)

  known.update(
    f"{CONN_KEY_PREFIX}{name}.{prop}"
    for name, entry in manifest.connections.items()
    for prop in connection_of(entry).property_names
  )

  errors: list[str] = []
  for unit_name, run_entry in manifest.run.items():
    for var, value in run_entry.env.items():
      for ref in sorted(EnvTemplate(value).get_identifiers()):
        if ref in known:
          continue
        where = f"[run.{unit_name}.env]: {var} references ${{{ref}}}"
        conn = ref.removeprefix(CONN_KEY_PREFIX).split(".")[0]
        if ref.startswith(CONN_KEY_PREFIX) and conn not in manifest.connections:
          errors.append(f"{where}, but no connection {conn!r} is declared")
        elif "." not in ref:
          errors.append(f"{where}, which is not declared in [config] or [adv_config]")
        else:
          errors.append(f"{where}, which is not a known substitution")
  return errors


def _validate_volumes(manifest: Manifest) -> list[str]:
  errors: list[str] = []
  for name, volume in manifest.volumes.items():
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


def _validate_run_volumes(manifest: Manifest) -> list[str]:
  errors: list[str] = []
  for unit_name, run_entry in manifest.run.items():
    for volume_name, guest_path in run_entry.volumes.items():
      if volume_name not in manifest.volumes:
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


def _validate_routes(manifest: Manifest) -> list[str]:
  errors: list[str] = []

  owners: dict[str, list[str]] = {}
  for unit_name, run_entry in manifest.run.items():
    for name in run_entry.routes:
      owners.setdefault(name, []).append(f"[run.{unit_name}.routes]")
    for name in run_entry.ports:
      owners.setdefault(name, []).append(f"[run.{unit_name}.ports]")
  for name, where in owners.items():
    if len(where) > 1:
      errors.append(f"[run]: {name!r} is declared more than once: " + ", ".join(where))

  if manifest.app.network_mode == "host" and any(
    run_entry.routes or run_entry.ports for run_entry in manifest.run.values()
  ):
    errors.append("[run]: network_mode 'host' forbids [run.*.routes] and [run.*.ports]")

  return errors
