from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import psutil
import tomlkit
from pydantic import (
  BaseModel,
  ConfigDict,
  Field,
  ValidationError,
)
from tomlkit import TOMLDocument

from kelso.lib.apps import AppID
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.kproxy import DEFAULT_SUBNET_POOL, subnets
from kelso.lib.recovery import read_keyfile
from kelso.lib.repo import LOCAL_REPO, Repo, parse_github_url
from kelso.lib.util import validate_identifier

# Linux caps an interface name at 15 bytes (IFNAMSIZ less its NUL).
_ADAPTER_NAME = re.compile(r"[A-Za-z0-9_.@-]{1,15}")


class RouteAddressError(ValueError):
  pass


@dataclass(frozen=True)
class RouteAddress:
  ip: str = ""
  adapters: tuple[str, ...] = ()

  def __str__(self) -> str:
    return self.ip or ",".join(self.adapters)

  def __bool__(self) -> bool:
    return bool(self.ip or self.adapters)

  def addresses(self) -> tuple[str, ...]:
    if self.ip:
      return (self.ip,)
    if not self.adapters:
      return ()
    found = adapter_addresses()
    addresses = tuple(ip for name in self.adapters for ip in found.get(name, ()))
    if addresses:
      return addresses
    unknown = ", ".join(name for name in self.adapters if name not in found)
    empty = ", ".join(name for name in self.adapters if name in found)
    wrong = [f"no such adapter {unknown}"] if unknown else []
    wrong += [f"{empty} has no IPv4 address"] if empty else []
    raise RouteAddressError(f"route_address: {', and '.join(wrong)}")

  def first(self) -> str:
    addresses = self.addresses()
    return addresses[0] if addresses else ""


def parse_route_address(raw: str) -> RouteAddress:
  raw = raw.strip()
  if not raw:
    return RouteAddress()
  if _is_ip(raw):
    return RouteAddress(ip=str(ipaddress.ip_address(raw)))

  names = [name.strip() for name in raw.split(",")]
  if any(_is_ip(name) for name in names):
    raise RouteAddressError(
      f"route_address: {raw!r} mixes addresses; give a single IP address, or "
      f"only adapter names"
    )
  if "" in names:
    raise RouteAddressError(f"route_address: empty adapter name in {raw!r}")
  for name in names:
    if not _ADAPTER_NAME.fullmatch(name) or name in (".", ".."):
      raise RouteAddressError(
        f"route_address: {name!r} is neither an IP address nor an adapter name "
        f"such as eth0"
      )
  if repeated := sorted({name for name in names if names.count(name) > 1}):
    raise RouteAddressError(
      f"route_address: {', '.join(repeated)} listed more than once"
    )
  return RouteAddress(adapters=tuple(names))


def adapter_addresses() -> dict[str, list[str]]:
  return {
    name: [a.address for a in addrs if a.family == socket.AF_INET]
    for name, addrs in psutil.net_if_addrs().items()
  }


def _is_ip(text: str) -> bool:
  try:
    ipaddress.ip_address(text)
  except ValueError:
    return False
  return True


VOLUME_KINDS = ("data", "temp", "bulk", "logs")

VAR_DIRS = ("run", "conn", "logs", "temp", "lock")

# Under `$kelso/conf/`: the master key, kelsodb, and one logtab per app in apps/.
CONF_DIR = "conf"
MASTER_KEYFILE = "master.key"

REPOS_DIR = "repos"

# Built-in noop provider tag. Always present; operators may not redefine it.
NONE_ROUTE_PROVIDER_TAG = "none"
# Domain used for route URLs when a route is unassigned or assigned to none.
PLACEHOLDER_DOMAIN = "kelso.localhost"
# A route provider arg ending in this names a host secret instead of holding
# the value: `password_secret = "route_provider.web.password"`.
SECRET_ARG_SUFFIX = "_secret"


def parse_route_providers(route_name: str, raw: str) -> list[str]:
  tags = [tag.strip() for tag in raw.split(",")]
  if tags == [NONE_ROUTE_PROVIDER_TAG]:
    return []
  if NONE_ROUTE_PROVIDER_TAG in tags:
    raise ValueError(
      f"route {route_name}: {NONE_ROUTE_PROVIDER_TAG!r} cannot be combined with "
      f"other providers ({raw!r}); use {route_name}={NONE_ROUTE_PROVIDER_TAG} "
      f"alone to publish it nowhere"
    )
  if "" in tags:
    raise ValueError(f"route {route_name}: empty provider tag in {raw!r}")
  if repeated := sorted({tag for tag in tags if tags.count(tag) > 1}):
    raise ValueError(f"route {route_name}: {', '.join(repeated)} listed more than once")
  return tags


def format_route_providers(tags: list[str]) -> str:
  return ",".join(tags) or NONE_ROUTE_PROVIDER_TAG


RouteProviderKind = Literal["nginx_proxy_manager", "cloudflare_tunnel", "noop"]


logger = logging.getLogger("kelso.config")


def _expand_path(
  path: str, relative_base: Path, kelso_root: Path | None = None
) -> Path:
  if kelso_root is not None:
    path = path.replace("${kelso_root}", str(kelso_root))
  return (relative_base / Path(path).expanduser()).resolve()


class RepoEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str | None = None
  url: str | None = None


class RouteProviderEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  kind: RouteProviderKind
  domain: str
  args: dict[str, str] = Field(default_factory=dict)


class HostVolumeEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str
  readonly: bool = False
  require_mount: bool = False


class BackupKeep(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # Scheduled backups: the newest of each of the last n days, weeks and months.
  daily: int = Field(default=3, ge=0)
  weekly: int = Field(default=2, ge=0)
  monthly: int = Field(default=1, ge=0)
  # Ones you asked for. Those taken before an update or a restore are kept
  # apart, the newest one of each, so they never push these out.
  manual: int = Field(default=5, ge=0)


class BackupEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # When kelsod backs everything up, as a cron schedule in local time. None,
  # the default, schedules nothing: `kelso init` writes one into config.toml,
  # and taking it out turns scheduled backups off.
  schedule: str | None = None
  # Refuse unless `backups/` resolves onto another filesystem than the kelso
  # root: the share it links into is mounted.
  require_mount: bool = False
  keep: BackupKeep = Field(default_factory=BackupKeep)


class KelsodEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # Also listen on this TCP port, for an ssh tunnel or a container the admin
  # socket cannot reach into. None, the default, is the socket alone.
  port: int | None = Field(default=None, ge=1, le=65535)
  # The address for `port`. Anything but loopback is the network, and the admin
  # API has no authentication.
  host: str = "127.0.0.1"
  # kelso's scheduled jobs when kelsod starts: "on_startup" runs each at once,
  # "skip" counts each as just run, so it waits for its schedule.
  startup_jobs: Literal["on_startup", "skip"] = "on_startup"
  # kelsod brings back the apps that were running in start groups 1 to this
  # when it starts. 0 brings back none; group 0 starts with kelsod regardless.
  startup_run_level: int = Field(default=9, ge=0, le=9)


class ConfigFile(BaseModel):
  model_config = ConfigDict(extra="forbid")

  port_base: int = 41000
  subnet_pool: str = DEFAULT_SUBNET_POOL
  route_address: str = ""
  link_address: str = ""
  default_route_provider: str = NONE_ROUTE_PROVIDER_TAG
  route_provider: dict[str, RouteProviderEntry] = Field(default_factory=dict)
  host_volume: dict[str, HostVolumeEntry] = Field(default_factory=dict)
  backup: BackupEntry = Field(default_factory=BackupEntry)
  kelsod: KelsodEntry = Field(default_factory=KelsodEntry)


@dataclass(frozen=True)
class HostVolume:
  tag: str
  path: Path
  readonly: bool = False
  # When true, refuse unless `path` is an active mount point (NFS, etc.).
  # The bare path can exist as an empty directory when the mount is down.
  require_mount: bool = False


class Config:
  """config.toml as loaded, and where everything under the kelso root lives."""

  def __init__(
    self,
    config_path: Path,
    kelso_root: Path,
    master_key: str,
    port_base: int,
    default_route_provider: str,
    route_providers: dict[str, RouteProviderEntry],
    route_address: str = "",
    link_address: str = "",
    extra_repos: dict[str, Repo] | None = None,
    host_volumes: dict[str, HostVolume] | None = None,
    backup: BackupEntry | None = None,
    subnet_pool: str = DEFAULT_SUBNET_POOL,
    kelsod: KelsodEntry | None = None,
  ) -> None:
    self.config_path, self.kelso_root, self.master_key = (
      config_path,
      kelso_root,
      master_key,
    )
    self.port_base, self.subnet_pool = port_base, subnet_pool
    self.route_address: RouteAddress = parse_route_address(route_address)
    self._link_address = link_address
    self.default_route_provider = default_route_provider
    self.route_providers = route_providers
    self.host_volumes: dict[str, HostVolume] = host_volumes or {}
    self.backup, self.kelsod = backup or BackupEntry(), kelsod or KelsodEntry()
    root = kelso_root
    self.repos_root = root / REPOS_DIR
    local = Repo(LOCAL_REPO, self.repos_root / LOCAL_REPO, "local")
    self.repos: dict[str, Repo] = {LOCAL_REPO: local, **(extra_repos or {})}
    self.backups_root = root / "backups"
    self.volume_roots = {kind: root / "volumes" / kind for kind in VOLUME_KINDS}
    self.conf_root = conf = root / CONF_DIR
    self.master_keyfile = conf / MASTER_KEYFILE
    self.kelsodb_path = conf / "kelsodb.logtab"
    self.app_config_root = conf / "apps"
    self.var_root = var = root / "var"
    self.lock_root, self.temp_root, self.run_root = (
      var / "lock",
      var / "temp",
      var / "run",
    )
    self.conn_root, self.activity_root = var / "conn", var / "logs"
    self.kelso_lockfile_path = self.lock_root / "kelso.lock"
    self.admin_socket_path = self.conn_root / "admin.sock"
    self.activity_log, self.metrics_log = (
      var / "activity.logtab",
      var / "metrics.logtab",
    )

  @property
  def link_address(self) -> str:
    """Where people reach a route's host port."""
    if self._link_address:
      return self._link_address
    try:
      return self.route_address.first() or "localhost"
    except RouteAddressError:
      return "localhost"

  def app_lockfile_path(self, app_id: AppID | str) -> Path:
    return self.lock_root / f"{app_id}.lock"

  def dangling_volume_root(self, kind: str) -> Path | None:
    root = self.volume_roots[kind]
    return root.readlink() if root.is_symlink() and not root.exists() else None

  def app_run_path(self, app_id: AppID) -> Path:
    return self.run_root / app_id

  def app_config_path(self, app_id: AppID | str) -> Path:
    return self.app_config_root / f"{app_id}.logtab"

  def app_config_ids(self) -> set[str]:
    found: set[str] = set()
    root = self.app_config_root
    for path in root.iterdir() if root.is_dir() else ():
      if path.suffix == ".logtab" and path.is_file():
        try:
          found.add(AppID(path.stem))
        except ValueError:
          continue
    return found

  def provider_domain(self, tag: str) -> str:
    conf = self.route_providers.get(tag)
    if conf is None or tag == NONE_ROUTE_PROVIDER_TAG:
      return PLACEHOLDER_DOMAIN
    return conf.domain

  def secret_references(self) -> dict[str, list[str]]:
    refs: dict[str, list[str]] = {}
    for tag, entry in sorted(self.route_providers.items()):
      for arg, name in sorted(entry.args.items()):
        if arg.endswith(SECRET_ARG_SUFFIX):
          refs.setdefault(name, []).append(f"route_provider.{tag}.args.{arg}")
    return refs


def load_config_file(config_file: str | Path) -> Config:
  config_path = Path(config_file).resolve()
  kelso_root = config_path.parent
  try:
    data = tomllib.loads(config_path.read_text())
  except tomllib.TOMLDecodeError as e:
    raise ValueError(f"config {config_path}: not valid TOML\n  {e}") from e
  # Soft-fail section: validated after the hard schema so a typo here cannot
  # take down every kelso command (see `_resolve_repos`).
  repo_raw = data.pop("repo", {})
  try:
    parsed = ConfigFile.model_validate(data)
  except ValidationError as e:
    raise ValueError(_fmt_validation_error(e, config_path)) from e
  errors = _validate_config(parsed)
  if errors:
    raise ValueError(f"config {config_path}: not valid\n  " + "\n  ".join(errors))

  def ep(p: str) -> Path:
    return _expand_path(p, kelso_root, kelso_root)

  master_keyfile = kelso_root / CONF_DIR / MASTER_KEYFILE
  master_key = read_keyfile(master_keyfile).master_key
  if not master_key:
    logger.debug("No recovery phrase in %s", master_keyfile)
  none = RouteProviderEntry(kind="noop", domain=PLACEHOLDER_DOMAIN)
  return Config(
    config_path=config_path,
    kelso_root=kelso_root,
    master_key=master_key,
    port_base=parsed.port_base,
    subnet_pool=parsed.subnet_pool,
    route_address=parsed.route_address,
    link_address=parsed.link_address,
    default_route_provider=parsed.default_route_provider,
    route_providers={NONE_ROUTE_PROVIDER_TAG: none, **parsed.route_provider},
    extra_repos=_resolve_repos(repo_raw, kelso_root / REPOS_DIR, ep),
    host_volumes={
      tag: HostVolume(tag, ep(entry.path), entry.readonly, entry.require_mount)
      for tag, entry in parsed.host_volume.items()
    },
    backup=parsed.backup,
    kelsod=parsed.kelsod,
  )


def _fmt_validation_error(e: ValidationError, source: Path) -> str:
  lines = [f"config {source}: {e.error_count()} validation error(s)"]
  for err in e.errors():
    loc = ".".join(str(p) for p in err["loc"]) or "<root>"
    got = "" if err.get("input") is None else f" (got: {err['input']!r})"
    problem = f"{err['msg']}{got}"
    if err["type"] == "extra_forbidden":
      problem = "not a setting; check its spelling or delete it"
    lines.append(f"  {loc}: {problem}")
  return "\n".join(lines)


def _validate_config(parsed: ConfigFile) -> list[str]:
  errors: list[str] = []
  none, providers = NONE_ROUTE_PROVIDER_TAG, parsed.route_provider
  if none in providers:
    errors.append(
      f"route_provider tag {none!r} is reserved; "
      f"remove [route_provider.{none}] from config.toml"
    )
  checks = [(subnets, parsed.subnet_pool, "subnet_pool: ")]
  if parsed.backup.schedule is not None:
    checks.append((CronSchedule.parse, parsed.backup.schedule, "[backup] schedule: "))
  for section, tags in (
    ("route_provider", providers),
    ("host_volume", parsed.host_volume),
  ):
    checks += [
      (validate_identifier, tag, f"{section} tag {tag!r} is not a valid name: ")
      for tag in tags
    ]
  checks.append((parse_route_address, parsed.route_address, ""))
  for check, value, prefix in checks:
    try:
      check(value)
    except ValueError as e:
      errors.append(f"{prefix}{e}")
  proxying = sorted(tag for tag, entry in providers.items() if entry.kind != "noop")
  if proxying and not parsed.route_address:
    errors.append(
      f"route_provider {proxying} need route_address to point at; set "
      f'route_address = "<an IP, or adapters such as eth0>" in config.toml'
    )
  default = parsed.default_route_provider
  if not default:
    errors.append(
      f"default_route_provider must be a non-empty string tag (or omit it for {none!r})"
    )
  elif default not in {none, *providers}:
    errors.append(
      f"default_route_provider {default!r} is not a configured route_provider; "
      f"add [route_provider.{default}] or set default_route_provider to a known tag"
    )
  return errors


def _resolve_repos(entries: Any, repos_root: Path, ep) -> dict[str, Repo]:
  def refuse(problem: str) -> dict[str, Repo]:
    logger.error("%s. Ignoring every [repo] until config.toml is fixed", problem)
    return {}

  if not isinstance(entries, dict):
    return refuse("repo must be a table of [repo.<name>] entries")

  repos: dict[str, Repo] = {}
  local_path = repos_root / LOCAL_REPO
  names_by_path = {local_path: LOCAL_REPO}

  for name, entry in entries.items():
    try:
      parsed = RepoEntry.model_validate(entry)
    except ValidationError:
      return refuse(
        f"repo {name!r} takes one of path or url, e.g. "
        f'[repo.dev] with path = "~/code/bundles"'
      )

    if (parsed.path is None) == (parsed.url is None):
      return refuse(
        f"repo {name!r} needs exactly one of path (a directory on this "
        f"machine) or url (a GitHub folder to mirror)"
      )

    try:
      validate_identifier(name)
    except ValueError as e:
      return refuse(f"repo name {name!r} is not a valid name: {e}")

    if name == LOCAL_REPO:
      return refuse(
        f"repo {name!r} collides with the built-in {LOCAL_REPO!r} repo at "
        f"{local_path}; give it another name"
      )

    if parsed.url is not None:
      try:
        remote = parse_github_url(parsed.url)
      except ValueError as e:
        return refuse(f"repo {name!r} has an unusable url: {e}")
      checkout = repos_root / name
      repos[name] = Repo(
        name, checkout.joinpath(*remote.path), "github", remote, checkout
      )
      names_by_path[repos_root / name] = name
      continue

    assert parsed.path is not None
    path = ep(parsed.path)
    if path in names_by_path:
      return refuse(
        f"repo {name!r} points at {path}, which is already the "
        f"{names_by_path[path]!r} repo; every app there would resolve twice"
      )

    names_by_path[path] = name
    repos[name] = Repo(name, path, "local")

  return repos


# Where kelso looks for a root, in order, when nothing names one.
ROOT_LOCATIONS = [Path("~/kelso"), Path("~/.local/kelso"), Path("/kelso")]


def load_config() -> Config | None:
  named = os.environ.get("KELSO_ROOT")
  roots = [Path(named)] if named else ROOT_LOCATIONS
  for root in roots:
    path = (root.expanduser() / "config.toml").resolve()
    if path.is_file():
      logger.debug(f"Loading from {path}")
      return load_config_file(path)
    if named:
      raise RuntimeError(
        f"KELSO_ROOT is set, but no config file exists at {path}. Run "
        f"`kelso init` to set it up there, or unset KELSO_ROOT."
      )
  searched = ", ".join(str(root.expanduser()) for root in roots)
  logger.warning(f"No kelso config found. Searched: {searched}")
  return None


if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx


@contextmanager
def edit_config(ctx: KelsoCtx) -> Iterator[TOMLDocument]:
  """The config.toml document to change; written back only if the result loads."""
  path = ctx.config.config_path
  document = tomlkit.parse(path.read_text())
  yield document
  incoming = path.with_name(f".{path.name}.incoming")
  incoming.write_text(tomlkit.dumps(document).rstrip("\n") + "\n")
  try:
    load_config_file(incoming)
  except (ValueError, RuntimeError) as e:
    incoming.unlink(missing_ok=True)
    raise ValueError(f"Refusing to write {path}: the result is not valid.\n{e}") from e
  os.replace(incoming, path)


def _table(**items):
  table = tomlkit.table()
  table.update(items)
  table.add(tomlkit.nl())
  return table


def _section(document: TOMLDocument, name: str):
  if name not in document:
    document[name] = tomlkit.table(is_super_table=True)
  return document[name]


def _put_host_volume(
  ctx: KelsoCtx, tag: str, path: str, readonly: bool, require_mount: bool
) -> None:
  config = ctx.config
  resolved = _expand_path(path, config.config_path.parent, config.kelso_root)
  if not resolved.exists():
    raise ValueError(
      f"No such directory: {resolved}\n"
      f"Create it first, or point the host volume somewhere that exists."
    )
  if not resolved.is_dir():
    raise ValueError(f"Host volume path is not a directory: {resolved}")
  if require_mount and not resolved.is_mount():
    # Not an error: a share being down is what require_mount catches at start
    # time, and kelso has to stay configurable while it is down.
    logger.warning(
      "%s is not a mount point right now; require_mount will refuse to start "
      "an app bound to it until the share is mounted",
      resolved,
    )
  flags = {"readonly": readonly, "require_mount": require_mount}
  flags = {name: True for name, on in flags.items() if on}
  with edit_config(ctx) as document:
    _section(document, "host_volume")[tag] = _table(path=path, **flags)


def add_host_volume(
  ctx: KelsoCtx, tag: str, path: str, *, readonly=False, require_mount=False
) -> None:
  validate_identifier(tag)
  if tag in ctx.config.host_volumes:
    raise ValueError(
      f"Host volume {tag!r} already exists ({ctx.config.host_volumes[tag].path}). "
      f"Change it with `kelso system host-volume --set {tag}=<path>`."
    )
  _put_host_volume(ctx, tag, path, readonly, require_mount)


def set_host_volume(
  ctx: KelsoCtx, tag: str, path: str, *, readonly=False, require_mount=False
) -> None:
  if tag not in ctx.config.host_volumes:
    known = ", ".join(sorted(ctx.config.host_volumes)) or "(none)"
    raise ValueError(
      f"No host volume {tag!r}; known tags: {known}. "
      f"Add it with `kelso system host-volume --add {tag}=<path>`."
    )
  _put_host_volume(ctx, tag, path, readonly, require_mount)


def remove_host_volume(ctx: KelsoCtx, tag: str) -> None:
  if tag not in ctx.config.host_volumes:
    known = ", ".join(sorted(ctx.config.host_volumes)) or "(none)"
    raise ValueError(f"No host volume {tag!r}; known tags: {known}")
  with edit_config(ctx) as document:
    del document["host_volume"][tag]


def add_repo(ctx: KelsoCtx, name: str, *, path: str = "", url: str = "") -> None:
  validate_identifier(name)
  if bool(path) == bool(url):
    raise ValueError("A repo needs exactly one of a local path or a github:// url")
  if name == LOCAL_REPO:
    raise ValueError(
      f"{LOCAL_REPO!r} is the built-in repo at {ctx.config.repos_root / LOCAL_REPO}; "
      f"give this one another name."
    )
  with edit_config(ctx) as document:
    repos = _section(document, "repo")
    if name in repos:
      raise ValueError(
        f"Repo {name!r} already exists in {ctx.config.config_path}. Add this one "
        f"under a different name, or remove that one with "
        f"`kelso repo remove {name}`."
      )
    repos[name] = _table(path=path) if path else _table(url=url)


def remove_repo(ctx: KelsoCtx, name: str) -> None:
  with edit_config(ctx) as document:
    repos = document.get("repo") or {}
    if name not in repos:
      raise ValueError(f"Repo {name!r} is not in {ctx.config.config_path}")
    del repos[name]


def set_route_provider(
  ctx: KelsoCtx, tag: str, *, kind: str, domain: str, args: dict[str, str]
) -> None:
  validate_identifier(tag)
  with edit_config(ctx) as document:
    if args:
      # The args table is written last, so it carries the blank line.
      table = tomlkit.table()
      table.update(kind=kind, domain=domain, args=_table(**args))
    else:
      table = _table(kind=kind, domain=domain)
    _section(document, "route_provider")[tag] = table


def set_route_address(ctx: KelsoCtx, address: str) -> None:
  if not address:
    raise ValueError("route_address cannot be empty")
  with edit_config(ctx) as document:
    document["route_address"] = address
