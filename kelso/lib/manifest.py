import posixpath
import re
import shlex
import tomllib
from collections.abc import Iterable, Mapping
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
    "cap_drop",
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
  startup_await: bool = False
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


SignInKind = Literal["header", "session"]
_HEADER_NAME = r"^[A-Za-z0-9][A-Za-z0-9-]*$"
HeaderName = Annotated[str, Field(pattern=_HEADER_NAME)]


class SignInCommandsEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  session: Identifier | None = None
  accounts: Identifier | None = None


class SignInCheckEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str
  headers: list[HeaderName] = Field(default_factory=list)
  query: list[str] = Field(default_factory=list)


def _template_refs(values: Iterable[str]) -> tuple[str, ...]:
  return tuple(
    sorted({ref for v in values for ref in EnvTemplate(v).get_identifiers()})
  )


class SignInEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # None still leaves `open_paths`, `login_paths` and `check`.
  kind: SignInKind | None = None
  user_header: HeaderName | None = None
  commands: SignInCommandsEntry | None = None
  # Values may reference secrets.
  headers: dict[HeaderName, str] = Field(default_factory=dict)
  accounts: list[str] = Field(default_factory=list)
  entry_path: str | None = None
  open_paths: list[str] = Field(default_factory=list)
  login_paths: list[str] = Field(default_factory=list)
  check: SignInCheckEntry | None = None


@dataclass(frozen=True)
class FixedAccounts:
  names: tuple[str, ...]

  def __post_init__(self) -> None:
    if not self.names:
      raise ValueError("FixedAccounts requires at least one account")


@dataclass(frozen=True)
class DynamicAccounts:
  command: str


AccountSource = FixedAccounts | DynamicAccounts | None


@dataclass(frozen=True)
class HeaderBrowserSignIn:
  user_header: str
  headers: tuple[tuple[str, str], ...] = ()
  entry_path: str | None = None
  accounts: AccountSource = None

  @property
  def config_refs(self) -> tuple[str, ...]:
    return _template_refs(value for _, value in self.headers)

  @property
  def header_names(self) -> tuple[str, ...]:
    return tuple(dict.fromkeys((self.user_header, *(name for name, _ in self.headers))))


@dataclass(frozen=True)
class SessionBrowserSignIn:
  command: str
  accounts: AccountSource = None


BrowserSignIn = HeaderBrowserSignIn | SessionBrowserSignIn


@dataclass(frozen=True)
class TokenCheck:
  path: str
  headers: tuple[str, ...] = ()
  query: tuple[str, ...] = ()

  def __post_init__(self) -> None:
    if not self.headers and not self.query:
      raise ValueError("TokenCheck requires headers or query")


@dataclass(frozen=True)
class ClientAccess:
  open_paths: tuple[str, ...] = ()
  login_paths: tuple[str, ...] = ()
  check: TokenCheck | None = None

  def __post_init__(self) -> None:
    if not self.open_paths and not self.login_paths and self.check is None:
      raise ValueError("ClientAccess requires open_paths, login_paths, or check")


@dataclass(frozen=True)
class SignInSpec:
  browser: BrowserSignIn | None = None
  client: ClientAccess | None = None

  def __post_init__(self) -> None:
    if self.browser is None and self.client is None:
      raise ValueError("SignInSpec requires browser or client")
    if (
      isinstance(self.browser, HeaderBrowserSignIn)
      and self.client is not None
      and self.client.check is not None
    ):
      sent = {name.lower() for name in self.browser.header_names}
      if clash := [h for h in self.client.check.headers if h.lower() in sent]:
        raise ValueError(
          f"TokenCheck headers overlap gateway-sent headers: {', '.join(clash)}"
        )


def sign_in_of(entry: SignInEntry) -> SignInSpec:
  browser: BrowserSignIn | None = None
  if entry.kind is not None:
    accounts: AccountSource = (
      FixedAccounts(tuple(entry.accounts))
      if entry.accounts
      else DynamicAccounts(entry.commands.accounts)
      if entry.commands and entry.commands.accounts is not None
      else None
    )
    if entry.kind == "header":
      assert entry.user_header is not None
      browser = HeaderBrowserSignIn(
        entry.user_header, tuple(entry.headers.items()), entry.entry_path, accounts
      )
    else:
      assert entry.commands is not None and entry.commands.session is not None
      browser = SessionBrowserSignIn(entry.commands.session, accounts)
  client = (
    ClientAccess(
      tuple(entry.open_paths),
      tuple(entry.login_paths),
      TokenCheck(entry.check.path, tuple(entry.check.headers), tuple(entry.check.query))
      if entry.check
      else None,
    )
    if entry.open_paths or entry.login_paths or entry.check
    else None
  )
  return SignInSpec(browser, client)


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
  # Keyed by route name.
  sign_in: dict[Identifier, SignInEntry] = Field(default_factory=dict)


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

  # A series is named for its app, so two of these ports would share names.
  metrics_ports = [
    f"[run.{unit}.ports.{name}]"
    for unit, entry in manifest.run.items()
    for name, port in entry.ports.items()
    if port.type == PortType.PROMETHEUS
  ]
  if len(metrics_ports) > 1:
    errors.append(f"{', '.join(metrics_ports)}: an app has one prometheus port at most")

  awaited = [unit for unit, entry in manifest.run.items() if entry.startup_await]
  if len(awaited) > 1:
    errors.append(
      f"{', '.join(f'[run.{unit}]' for unit in awaited)}: an app awaits one unit "
      "at most; set startup_await = true on only one"
    )
  errors.extend(
    f"[run.{unit}]: a startup_await unit runs once each start and is never "
    'restarted; remove restart = "yes"'
    for unit in awaited
    if manifest.run[unit].restart == "yes"
    and "restart" in manifest.run[unit].model_fields_set
  )
  if main_run_unit in awaited:
    errors.append(
      f"[run.{main_run_unit}]: startup_await is for a unit that runs before the "
      f"main unit ({main_run_unit}), not the main unit itself"
    )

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


def _validate_sign_in(manifest: Manifest) -> list[str]:
  routes = {name for entry in manifest.run.values() for name in entry.routes}
  errors = []
  for name, sign_in in manifest.sign_in.items():
    if name not in routes:
      errors.append(f"[sign_in.{name}]: {name!r} is not a route declared in [run]")
    errors.extend(
      f"[sign_in.{name}]: {error}" for error in _sign_in_errors(sign_in, manifest)
    )
  return errors


def _sign_in_errors(sign_in: SignInEntry, manifest: Manifest) -> list[str]:
  errors: list[str] = []
  cmds = sign_in.commands
  session_cmd = cmds.session if cmds else None
  accounts_cmd = cmds.accounts if cmds else None
  if sign_in.kind is None:
    if not sign_in.open_paths and not sign_in.login_paths and sign_in.check is None:
      errors.append("needs a kind, open_paths, login_paths or check")
    errors.extend(
      f"{name} needs a kind"
      for name in ("user_header", "headers", "entry_path", "commands", "accounts")
      if getattr(sign_in, name)
    )
  elif sign_in.kind == "header":
    if sign_in.user_header is None:
      errors.append('kind "header" needs user_header')
    if session_cmd is not None:
      errors.append('commands.session is only for kind "session"')
  else:
    if session_cmd is None:
      errors.append('kind "session" needs commands.session, a [commands] entry')
    errors.extend(
      f'{name} is only for kind "header"'
      for name in ("user_header", "headers", "entry_path")
      if getattr(sign_in, name)
    )
  if sign_in.kind is not None and cmds is not None:
    if session_cmd is None and accounts_cmd is None:
      errors.append("commands needs session or accounts")
    for role, cmd in (("session", session_cmd), ("accounts", accounts_cmd)):
      if cmd is not None and cmd not in manifest.commands:
        errors.append(f"commands.{role} {cmd!r} is not declared in [commands]")
    if sign_in.accounts and accounts_cmd is not None:
      errors.append("accounts and commands.accounts cannot both be set")
  if sign_in.entry_path is not None:
    if (
      not sign_in.entry_path.startswith("/")
      or sign_in.entry_path.startswith("//")
      or "\r" in sign_in.entry_path
      or "\n" in sign_in.entry_path
    ):
      errors.append("entry_path must be a path starting with a single /")
    errors.extend(
      f"entry_path references ${{{ref}}}; it can only use ${{return_path}}"
      for ref in sorted(EnvTemplate(sign_in.entry_path).get_identifiers())
      if ref != "return_path"
    )
  errors.extend(_open_path_errors("open_paths", sign_in.open_paths))
  errors.extend(_open_path_errors("login_paths", sign_in.login_paths))
  if sign_in.check is not None:
    errors.extend(_check_errors(sign_in.check, sign_in))
  config = manifest.config.keys() | manifest.adv_config.keys()
  errors.extend(
    f"headers references ${{{ref}}}, which is not declared in [config] or [adv_config]"
    for ref in _template_refs(sign_in.headers.values())
    if ref not in config
  )
  return errors


_QUERY_NAME = re.compile(r"[A-Za-z0-9._-]+")
# No # : a gateway adds a query after the path.
_CHECK_PATH = re.compile(r"/[\x21\x22\x24-\x7e]*")


def _check_errors(check: SignInCheckEntry, sign_in: SignInEntry) -> list[str]:
  errors = []
  if not _CHECK_PATH.fullmatch(check.path) or "//" in check.path:
    errors.append(
      "check.path must be a path starting with a single /, in plain ASCII with "
      "no //, # or spaces"
    )
  sent = {name.lower() for name in (sign_in.user_header, *sign_in.headers) if name}
  for name in check.headers:
    if name.lower() in ("cookie", "host"):
      errors.append(
        f"check.headers cannot hold {name}: a token travels in a header of its own"
      )
    elif name.lower() in sent:
      errors.append(
        f"check.headers cannot hold {name}, which a gateway sends itself and "
        "takes off every request"
      )
  if not check.headers and not check.query:
    errors.append("check needs headers or query: where a client carries its token")
  errors.extend(
    f"check.query entry {name!r} must be a parameter name: letters, digits, -, . and _"
    for name in check.query
    if not _QUERY_NAME.fullmatch(name)
  )
  return errors


_OPEN_PATH_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789._~-")


# A * is one whole part, never the first or the last. One trailing / is allowed.
def _open_path_ok(path: str) -> bool:
  first, *parts = path.removesuffix("/").split("/")
  return (
    first == ""
    and bool(parts)
    and "*" not in (parts[0], parts[-1])
    and all(
      part == "*" or (part not in ("", ".", "..") and _OPEN_PATH_CHARS.issuperset(part))
      for part in parts
    )
  )


def _open_path_errors(key: str, paths: list[str]) -> list[str]:
  errors = []
  for path in paths:
    if path.strip("/") == "":
      errors.append(
        f"{key} cannot hold {path!r}, which leaves the whole app "
        "open; an operator who wants that turns the app's sign-in off in their "
        "gateway"
      )
    elif not _open_path_ok(path.lower()):
      errors.append(
        f"{key} entry {path!r} must be a path prefix such as "
        '"/api/": lower-case letters, digits, -, ., _, ~ and /, with no // and '
        "no . or .. segments. A * stands for one whole segment, never the first "
        'or the last, as in "/items/*/images"'
      )
    elif path != path.lower():
      errors.append(
        f"{key} entry {path!r} must be in lower case, as a gateway "
        f"matches paths in lower case: write {path.lower()!r}"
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
