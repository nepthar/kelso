import posixpath
import shlex
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self, get_args

from pydantic import (
  BaseModel,
  ConfigDict,
  Field,
  ValidationError,
  field_validator,
  model_validator,
)

from kelso.lib.apps import AppID
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.kproxy import KPROXY_SERVICE, endpoint_name, forward_target
from kelso.lib.util import (
  KELSO_GUEST_DIR,
  KLSO_KEY_PREFIX,
  KLSO_KEYS,
  ROUTE_KEY_PREFIX,
  EnvTemplate,
  Identifier,
  validate_identifier,
)

if TYPE_CHECKING:
  from kelso.lib.config import Config

CONN_KEY_PREFIX = "conn."


@dataclass(frozen=True)
class MountKind:
  name: str
  # What the app gets; also the danger callout.
  desc: str
  host_path: Callable[["Config"], Path]
  # Property -> value, given the config and where the host path is mounted.
  properties: Callable[["Config", str], dict[str, str]]
  property_names: tuple[str, ...]


MOUNT_KINDS = {
  kind.name: kind
  for kind in (
    MountKind(
      "kelso.admin",
      "kelsod's admin API: full control of kelso",
      lambda config: config.conn_root,
      lambda config, mounted: {"socket": f"{mounted}/admin.sock"},
      ("socket",),
    ),
    MountKind(
      "docker.admin",
      "the docker daemon: full control of the host",
      lambda config: Path("/var/run/docker.sock"),
      lambda config, mounted: {"socket": mounted, "host": f"unix://{mounted}"},
      ("socket", "host"),
    ),
  )
}


@dataclass(frozen=True)
class MountConnection:
  kind: MountKind

  @property
  def property_names(self) -> tuple[str, ...]:
    return self.kind.property_names


@dataclass(frozen=True)
class WebConnection:
  hosts: tuple[str, ...]
  property_names: ClassVar[tuple[str, ...]] = ()


@dataclass(frozen=True)
class HttpConnection:
  # host:port, which may hold `${config}` references.
  address: str
  property_names: ClassVar[tuple[str, ...]] = ("host", "url")

  @staticmethod
  def properties(host: str) -> dict[str, str]:
    return {"host": host, "url": f"http://{host}"}


NetworkConnection = WebConnection | HttpConnection
Connection = MountConnection | NetworkConnection


def network_connections(
  connections: Mapping[str, Connection],
) -> dict[str, NetworkConnection]:
  return {
    name: conn
    for name, conn in connections.items()
    if not isinstance(conn, MountConnection)
  }


def guest_path(name: str) -> str:
  return f"/run/kelso/conn/{name}"


@dataclass(frozen=True)
class AppOption:
  name: str
  desc: str
  default: Callable[[AppID], str]
  check: Callable[[str], None]
  choices: tuple[str, ...] | None = None
  labels: tuple[str, ...] = ()

  def validate(self, value: str) -> None:
    try:
      self.check(value)
    except ValueError as error:
      raise ValueError(f"{self.name} {value!r}: {error}") from None


def _subdomain(value: str) -> None:
  try:
    validate_identifier(value)
  except ValueError:
    raise ValueError("use letters, digits, _ and -, with no periods") from None


def _int_between(low: int, high: int | None) -> Callable[[str], None]:
  def check(value: str) -> None:
    number = int(value) if value.lstrip("-").isdigit() else None
    if number is None or number < low or (high is not None and number > high):
      bounds = f"from {low} to {high}" if high is not None else f"{low} or more"
      raise ValueError(f"must be a whole number {bounds}")

  return check


# The named start groups. The odd numbers between them are free, for
# squeezing something in.
START_GROUPS = {
  0: "init",
  2: "support services",
  4: "routing & connections",
  6: "apps (default)",
  9: "last",
}


def start_group_name(order: int) -> str:
  name = START_GROUPS.get(order)
  return f"{order}: {name}" if name else str(order)


APP_OPTIONS: dict[str, AppOption] = {
  option.name: option
  for option in (
    AppOption(
      "subdomain",
      "Subdomain for published routes",
      lambda app: AppID(app).stem,
      _subdomain,
    ),
    AppOption(
      "start_group",
      "Startup group order used with `kelso up` and `kelso down`",
      lambda app: "6",
      _int_between(0, 9),
      tuple(str(n) for n in range(10)),
      tuple(start_group_name(n) for n in range(10)),
    ),
  )
}


def validate_option(name: str, value: str) -> None:
  option = APP_OPTIONS.get(name)
  if option is not None:
    option.validate(value)


NetworkMode = Literal["open", "restrict", "ask", "watch", "host"]
NETWORK_MODES: tuple[str, ...] = get_args(NetworkMode)
# The modes that run an app behind kproxy, and kproxy's policy for unlisted hosts.
PROXIED_MODES = {"restrict": "deny", "ask": "ask", "watch": "allow"}
VolumeKind = Literal["app", "data", "temp", "bulk", "logs", "host"]


class ConfigError(ValueError):
  pass


class Entry(BaseModel):
  model_config = ConfigDict(extra="forbid")


class AppSection(Entry):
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


class VolumeEntry(Entry):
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


class ConfigEntry(Entry):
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
    def number(text: str) -> int:
      if not text.isdigit() or not (1 <= int(text) <= 65535):
        raise ValueError(f"port {value!r}: {text!r} is not a port number (1-65535)")
      return int(text)

    ports, _, proto = value.partition("/")
    host, separator, container = ports.partition(":")
    if separator and not container:
      raise ValueError(f"port {value!r}: container port is required after ':'")
    if proto and proto not in ("tcp", "udp"):
      raise ValueError(f"port {value!r}: unknown proto {proto!r}; expected tcp, udp")
    if not separator:
      return cls(-1, number(host), proto or "tcp")
    return cls(number(host), number(container), proto or "tcp")


class PortEntry(Entry):
  port: str
  desc: str = ""

  @model_validator(mode="after")
  def check_port(self) -> Self:
    PortSpec.parse(self.port)
    return self

  @property
  def port_spec(self) -> PortSpec:
    return PortSpec.parse(self.port)


class RouteEntry(PortEntry):
  admin: bool = False
  scheme: Literal["http", "https"] = "http"

  @model_validator(mode="after")
  def check_route_port(self) -> Self:
    if "/" in self.port:
      raise ValueError(
        f"route port {self.port!r}: a route is HTTP; "
        "declare a tcp or udp port under [run.<unit>.ports]"
      )
    return self


# Compose service keys kelso generates itself; [run.<unit>.compose] may not
# shadow them -- those settings go through the dedicated manifest fields.
_COMPOSE_MANAGED_KEYS = frozenset(
  "image hostname command environment volumes ports labels restart network_mode "
  "healthcheck".split()
)

# Compose keys that pass through without a warning: they shape how a container
# runs, not what it can reach outside itself. Any other key is warned about.
_COMPOSE_ALLOWED_KEYS = frozenset(
  "depends_on stop_grace_period stop_signal init pull_policy platform profiles "
  "deploy cpus cpu_shares cpu_period cpu_quota mem_limit mem_reservation "
  "memswap_limit shm_size oom_score_adj pids_limit ulimits "
  "user working_dir entrypoint read_only tmpfs tty stdin_open "
  "dns dns_search extra_hosts expose logging labels_file".split()
)


def unlisted_compose_options(compose: Mapping[str, Any]) -> dict[str, Any]:
  return {k: compose[k] for k in sorted(compose) if k not in _COMPOSE_ALLOWED_KEYS}


class RunEntry(Entry):
  image: str
  cmd: list[str] | None = None
  volumes: dict[Identifier, str] = Field(default_factory=dict)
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


class CommandEntry(Entry):
  # Run by the unit's `shell`, with operator arguments added as typed.
  cmd: str
  run_unit: Identifier = "main"
  desc: str = ""


class MountEntry(Entry):
  # The names in MOUNT_KINDS.
  kind: Literal["kelso.admin", "docker.admin"]
  desc: str = ""


class WebEntry(Entry):
  kind: Literal["web"]
  hosts: list[str] = Field(min_length=1)
  desc: str = ""


class HttpEntry(Entry):
  kind: Literal["http"]
  address: str
  desc: str = ""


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


class CronEntry(Entry):
  # Five-field cron, in the host's local time.
  schedule: str
  # A [commands] entry; cron says when, the command says what.
  command: Identifier
  args: str = ""


class Manifest(Entry):
  app: AppSection

  run: dict[Identifier, RunEntry] = Field(default_factory=dict)
  config: dict[Identifier, ConfigEntry] = Field(default_factory=dict)
  adv_config: dict[Identifier, ConfigEntry] = Field(default_factory=dict)
  volumes: dict[Identifier, VolumeEntry] = Field(default_factory=dict)
  commands: dict[Identifier, CommandEntry] = Field(default_factory=dict)
  cron: dict[Identifier, CronEntry] = Field(default_factory=dict)
  connections: dict[Identifier, ConnectionEntry] = Field(default_factory=dict)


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
    got = err.get("input")
    line = f"  {loc}: {err['msg']}" + (f" (got: {got!r})" if got is not None else "")
    if err["type"] == "missing" and loc == "app.network_mode":
      line = (
        f'  {loc}: required. One of "open", "restrict", "ask", "watch" or "host";'
        ' docs/manifest.md, "Network modes", says what each lets the app reach'
      )
    lines.append(line)
  return "\n".join(lines)


def _try(where: str, check, *args) -> list[str]:
  try:
    check(*args)
  except ValueError as e:
    return [f"{where}{e}"]
  return []


def _validate_manifest(app: AppID, manifest: Manifest) -> list[str]:
  errors: list[str] = []
  if manifest.app.app_id is not None and manifest.app.app_id != app:
    errors.append(
      f"[app]: app_id {manifest.app.app_id!r} does not match app_id {app!r}"
    )
  if manifest.app.main not in manifest.run:
    errors.append(f"[app]: main container ({manifest.app.main}) not found in [run]")
  errors += _validate_config(manifest)
  for name, volume in manifest.volumes.items():
    writable = "readonly" in volume.model_fields_set and not volume.readonly
    if volume.kind == "app" and writable:
      errors.append(
        f"[volumes.{name}]: app volumes are always mounted read-only; "
        "remove `readonly = false`"
      )
  for unit_name, run_entry in manifest.run.items():
    where = f"[run.{unit_name}.volumes]"
    for volume_name, guest_path in run_entry.volumes.items():
      if volume_name not in manifest.volumes:
        errors.append(f"{where}: volume {volume_name!r} is not declared in [volumes]")
      target = posixpath.normpath(guest_path)
      if target == KELSO_GUEST_DIR or target.startswith(f"{KELSO_GUEST_DIR}/"):
        errors.append(
          f"{where}: {volume_name} is mounted at {guest_path}, "
          f"but {KELSO_GUEST_DIR} is reserved for kelso; mount it somewhere else"
        )
  errors += _validate_routes(manifest)
  errors += _validate_env_refs(manifest)
  for name, entry in manifest.commands.items():
    if entry.run_unit not in manifest.run:
      errors.append(
        f"[commands.{name}]: run_unit {entry.run_unit!r} is not declared in [run]"
      )
  for name, entry in manifest.cron.items():
    where = f"[cron.{name}]: "
    if entry.command not in manifest.commands:
      errors.append(f"{where}command {entry.command!r} is not declared in [commands]")
    errors += _try(where, _next_run, entry.schedule)
    errors += _try(f"{where}args do not parse: ", shlex.split, entry.args)
  errors += _validate_network(manifest)
  errors += [
    f"[run.{unit_name}]: connection {name!r} is not declared in [connections]"
    for unit_name, run_entry in manifest.run.items()
    for name in run_entry.connections
    if name not in manifest.connections
  ]
  return errors


def _next_run(schedule: str) -> datetime:
  return CronSchedule.parse(schedule).next_after(datetime(2000, 1, 1))


# Compose keys kelso sets for an app behind kproxy. Any app but a host one can be
# put behind it with `kelso config <app> network.mode=...`, so they are reserved for all of them.
_PROXIED_COMPOSE_KEYS = frozenset({"dns", "networks"})


def _validate_network(manifest: Manifest) -> list[str]:
  errors: list[str] = []
  network = False
  for name, entry in manifest.connections.items():
    where = f"[connections.{name}]: "
    if isinstance(entry, HttpEntry):
      errors += [f"{where}{e}" for e in _http_errors(name, entry, manifest)]
    elif isinstance(entry, WebEntry):
      for host in entry.hosts:
        errors += _try(where, endpoint_name, host)
    network = network or not isinstance(entry, MountEntry)
  if manifest.app.network_mode == "host":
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
    if clashes := _PROXIED_COMPOSE_KEYS & run_entry.compose.keys():
      errors.append(
        f"[run.{unit_name}.compose]: kelso manages {', '.join(sorted(clashes))}"
      )
  return errors


def _http_errors(name: str, entry: HttpEntry, manifest: Manifest) -> list[str]:
  errors = _try("", endpoint_name, name)
  if name in manifest.run:
    errors.append(
      f"a run unit is also called {name!r}, and docker answers that name with "
      "the unit's container; rename one of them"
    )
  config = {**manifest.config, **manifest.adv_config}
  refs = EnvTemplate(entry.address).get_identifiers()

  def named(names) -> str:
    return ", ".join(f"${{{r}}}" for r in sorted(names))

  if secret := [ref for ref in refs if ref in config and config[ref].secret]:
    errors.append(
      f"address references {named(secret)}, which is "
      "secret; an address is shown in receipts and written to kproxy's rules"
    )
  if unknown := set(refs) - config.keys():
    errors.append(
      f"address references {named(unknown)}, which is not in [config] or [adv_config]"
    )
  elif not refs:
    errors += _try("", forward_target, entry.address)
  return errors


def _validate_config(manifest: Manifest) -> list[str]:
  errors = [
    f"[adv_config]: {name} is already declared in [config]; "
    f"move it to one section or the other"
    for name in sorted(manifest.config.keys() & manifest.adv_config.keys())
  ]
  sections = {"config": manifest.config, "adv_config": manifest.adv_config}
  for section, entries in sections.items():
    for name, entry in entries.items():
      option = APP_OPTIONS.get(name)
      if option is None:
        continue
      if entry.secret:
        errors.append(f"[{section}]: {name} is an app option and cannot be secret")
      elif entry.default is not None:
        errors += _try(f"[{section}]: default for ", option.validate, entry.default)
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
  known = {
    *manifest.config,
    *manifest.adv_config,
    *APP_OPTIONS,
    *(f"{KLSO_KEY_PREFIX}{key}" for key in KLSO_KEYS),
    *(f"{ROUTE_KEY_PREFIX}{name}" for e in manifest.run.values() for name in e.routes),
    *(
      f"{CONN_KEY_PREFIX}{name}.{prop}"
      for name, entry in manifest.connections.items()
      for prop in connection_of(entry).property_names
    ),
  }
  errors: list[str] = []
  for unit_name, run_entry in manifest.run.items():
    for var, value in run_entry.env.items():
      for ref in sorted(set(EnvTemplate(value).get_identifiers()) - known):
        where = f"[run.{unit_name}.env]: {var} references ${{{ref}}}"
        conn = ref.removeprefix(CONN_KEY_PREFIX).split(".")[0]
        if ref.startswith(CONN_KEY_PREFIX) and conn not in manifest.connections:
          errors.append(f"{where}, but no connection {conn!r} is declared")
        elif "." not in ref:
          errors.append(f"{where}, which is not declared in [config] or [adv_config]")
        else:
          errors.append(f"{where}, which is not a known substitution")
  return errors


def _validate_routes(manifest: Manifest) -> list[str]:
  # Route and port names are app-level identifiers, unique across run units and
  # each other: each names a host port, and a route also a subdomain label.
  owners: dict[str, list[str]] = {}
  for unit_name, run_entry in manifest.run.items():
    for kind in ("routes", "ports"):
      for name in getattr(run_entry, kind):
        owners.setdefault(name, []).append(f"[run.{unit_name}.{kind}]")
  errors = [
    f"[run]: {name!r} is declared more than once: " + ", ".join(where)
    for name, where in owners.items()
    if len(where) > 1
  ]
  if manifest.app.network_mode == "host" and owners:
    errors.append("[run]: network_mode 'host' forbids [run.*.routes] and [run.*.ports]")
  return errors
