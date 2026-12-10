import logging
import os
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import (
  BaseModel,
  ConfigDict,
  Field,
  ValidationError,
)

from kelso.lib.apps import AppID
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.kproxy import DEFAULT_SUBNET_POOL, subnets
from kelso.lib.recovery import read_keyfile
from kelso.lib.repo import LOCAL_REPO, Repo, parse_github_url
from kelso.lib.route_address import (
  RouteAddress,
  RouteAddressError,
  parse_route_address,
)
from kelso.lib.util import validate_identifier

VOLUME_KINDS = ("data", "temp", "bulk", "logs")

VAR_DIRS = (
  "run",
  "conn",
  "conn/kelso/admin",
  "conn/kelso/sign_in",
  "conn/kelso/app",
  "logs",
  "temp",
  "lock",
)

# Under `$kelso/conf/`: the master key, kelsodb, and one logtab per app in apps/.
CONF_DIR = "conf"
MASTER_KEYFILE = "master.key"

REPOS_DIR = "repos"

# Built-in noop provider tag. Always present; operators may not redefine it.
NONE_GATEWAY_PROVIDER_TAG = "none"
# Domain used for route URLs when a route is unassigned or assigned to none.
PLACEHOLDER_DOMAIN = "kelso.localhost"
# A gateway provider arg ending in this names a host secret instead of holding
# the value: `password_secret = "gateway_provider.web.password"`.
SECRET_ARG_SUFFIX = "_secret"


def parse_gateway_providers(route_name: str, raw: str) -> list[str]:
  tags = [tag.strip() for tag in raw.split(",")]
  if tags == [NONE_GATEWAY_PROVIDER_TAG]:
    return []
  if NONE_GATEWAY_PROVIDER_TAG in tags:
    raise ValueError(
      f"route {route_name}: {NONE_GATEWAY_PROVIDER_TAG!r} cannot be combined with "
      f"other providers ({raw!r}); use {route_name}={NONE_GATEWAY_PROVIDER_TAG} "
      f"alone to publish it nowhere"
    )
  if "" in tags:
    raise ValueError(f"route {route_name}: empty provider tag in {raw!r}")
  if repeated := sorted({tag for tag in tags if tags.count(tag) > 1}):
    raise ValueError(f"route {route_name}: {', '.join(repeated)} listed more than once")
  return tags


def format_gateway_providers(tags: list[str]) -> str:
  return ",".join(tags) or NONE_GATEWAY_PROVIDER_TAG


GatewayProviderKind = Literal[
  "nginx_proxy_manager",
  "pangolin",
  "cloudflare_tunnel",
  "kelso_gw",
  "kelso_gw_remote",
  "noop",
]
# The app a `kelso_gw` gateway provider sends routes to, unless its `app` arg
# names another.
GATEWAY_APP = "net.klso.kelso-gw"


logger = logging.getLogger("kelso.config")


def _expand_path(
  path: str, relative_base: Path, kelso_root: Path | None = None
) -> Path:
  if kelso_root is not None:
    path = path.replace("${kelso_root}", str(kelso_root))

  if path.startswith("~"):
    return Path(path).expanduser().resolve()

  p = Path(path)
  if p.is_absolute():
    return p.resolve()

  return (relative_base / p).resolve()


class RepoEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str | None = None
  url: str | None = None


class GatewayProviderEntry(BaseModel):
  model_config = ConfigDict(extra="forbid")

  kind: GatewayProviderKind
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
  # Also serve the sign-in API on this TCP port of `host`, for a gateway app
  # in a container its socket cannot reach into (Docker Desktop).
  sign_in_port: int | None = Field(default=None, ge=1, le=65535)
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
  # Whether `--dev` may load an app here: see `refuse_dev_load`.
  dev_mode: bool = False
  # Whether docker runs in a VM, as Docker Desktop does: see `show_to_docker`.
  # Unset, it is true on macOS.
  docker_in_vm: bool | None = None
  default_gateway_provider: str = NONE_GATEWAY_PROVIDER_TAG
  gateway_provider: dict[str, GatewayProviderEntry] = Field(default_factory=dict)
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
  config_path: Path
  kelso_root: Path
  repos: dict[str, Repo]
  master_key: str
  port_base: int
  subnet_pool: str
  route_address: RouteAddress
  default_gateway_provider: str
  gateway_providers: dict[str, GatewayProviderEntry]
  host_volumes: dict[str, HostVolume]
  backup: BackupEntry
  kelsod: KelsodEntry
  dev_mode: bool
  docker_in_vm: bool

  def __init__(
    self,
    config_path: Path,
    kelso_root: Path,
    master_key: str,
    port_base: int,
    default_gateway_provider: str,
    gateway_providers: dict[str, GatewayProviderEntry],
    route_address: str = "",
    link_address: str = "",
    extra_repos: dict[str, Repo] | None = None,
    host_volumes: dict[str, HostVolume] | None = None,
    backup: BackupEntry | None = None,
    subnet_pool: str = DEFAULT_SUBNET_POOL,
    kelsod: KelsodEntry | None = None,
    dev_mode: bool = False,
    docker_in_vm: bool = False,
  ) -> None:
    self.config_path = config_path
    self.kelso_root = kelso_root
    self.repos = {
      LOCAL_REPO: Repo(LOCAL_REPO, self.repos_root / LOCAL_REPO, "local"),
      **(extra_repos or {}),
    }
    self.master_key = master_key
    self.port_base = port_base
    self.subnet_pool = subnet_pool
    self.route_address = parse_route_address(route_address)
    self._link_address = link_address
    self.default_gateway_provider = default_gateway_provider
    self.gateway_providers = gateway_providers
    self.host_volumes = host_volumes or {}
    self.backup = backup or BackupEntry()
    self.kelsod = kelsod or KelsodEntry()
    self.dev_mode = dev_mode
    self.docker_in_vm = docker_in_vm

  @property
  def link_address(self) -> str:
    """Where people reach a route's host port."""
    if self._link_address:
      return self._link_address
    try:
      return self.route_address.first() or "localhost"
    except RouteAddressError:
      return "localhost"

  @property
  def repos_root(self) -> Path:
    return self.kelso_root / REPOS_DIR

  @property
  def var_root(self) -> Path:
    return self.kelso_root / "var"

  @property
  def lock_root(self) -> Path:
    return self.var_root / "lock"

  @property
  def kelso_lockfile_path(self) -> Path:
    return self.lock_root / "kelso.lock"

  def app_lockfile_path(self, app_id: AppID | str) -> Path:
    return self.lock_root / f"{app_id}.lock"

  @property
  def temp_root(self) -> Path:
    return self.var_root / "temp"

  @property
  def volume_roots(self) -> dict[str, Path]:
    return {kind: self.kelso_root / "volumes" / kind for kind in VOLUME_KINDS}

  def dangling_volume_root(self, kind: str) -> Path | None:
    root = self.volume_roots[kind]
    if root.is_symlink() and not root.exists():
      return root.readlink()
    return None

  @property
  def backups_root(self) -> Path:
    return self.kelso_root / "backups"

  @property
  def run_root(self) -> Path:
    return self.var_root / "run"

  @property
  def conf_root(self) -> Path:
    return self.kelso_root / CONF_DIR

  @property
  def master_keyfile(self) -> Path:
    return self.conf_root / MASTER_KEYFILE

  @property
  def kelsodb_path(self) -> Path:
    return self.conf_root / "kelsodb.logtab"

  @property
  def activity_log(self) -> Path:
    return self.var_root / "activity.logtab"

  @property
  def metrics_db(self) -> Path:
    return self.var_root / "metrics.db"

  @property
  def activity_root(self) -> Path:
    return self.var_root / "logs"

  def app_run_path(self, app_id: AppID) -> Path:
    return self.run_root / app_id

  @property
  def conn_root(self) -> Path:
    return self.var_root / "conn"

  @property
  def admin_socket_path(self) -> Path:
    return self.kelsod_socket_path("admin")

  @property
  def sign_in_socket_path(self) -> Path:
    return self.kelsod_socket_path("sign_in")

  @property
  def app_socket_path(self) -> Path:
    return self.kelsod_socket_path("app")

  def kelsod_socket_path(self, name: str) -> Path:
    # A folder each: a container is given the folder, so it sees one socket,
    # and still finds it after kelsod restarts and makes the socket again.
    return self.conn_root / "kelso" / name / f"{name}.sock"

  @property
  def app_config_root(self) -> Path:
    return self.conf_root / "apps"

  def app_config_path(self, app_id: AppID | str) -> Path:
    return self.app_config_root / f"{app_id}.logtab"

  def app_config_ids(self) -> set[str]:
    root = self.app_config_root
    if not root.is_dir():
      return set()
    found: set[str] = set()
    for path in root.iterdir():
      if path.suffix != ".logtab" or not path.is_file():
        continue
      app_id = path.name.removesuffix(".logtab")
      try:
        AppID(app_id)
      except ValueError:
        continue
      found.add(app_id)
    return found

  def provider_domain(self, tag: str) -> str:
    if not tag or tag == NONE_GATEWAY_PROVIDER_TAG:
      return PLACEHOLDER_DOMAIN
    conf = self.gateway_providers.get(tag)
    if conf is None:
      return PLACEHOLDER_DOMAIN
    return conf.domain

  def secret_references(self) -> dict[str, list[str]]:
    refs: dict[str, list[str]] = {}
    for tag, entry in sorted(self.gateway_providers.items()):
      for arg, name in sorted(entry.args.items()):
        if arg.endswith(SECRET_ARG_SUFFIX):
          refs.setdefault(name, []).append(f"gateway_provider.{tag}.args.{arg}")
    return refs


def load_config_file(config_file: str | Path) -> Config:
  config_path = Path(config_file).resolve()
  config_dir = config_path.parent
  kelso_root = config_dir

  try:
    with open(config_path, "rb") as f:
      data = tomllib.load(f)
  except tomllib.TOMLDecodeError as e:
    raise ValueError(f"config {config_path}: not valid TOML\n  {e}") from e

  # Soft-fail section: validated after the hard schema so a typo here cannot
  # take down every kelso command (see `_resolve_repos`).
  repo_raw = data.get("repo", {})
  parse_data = {k: v for k, v in data.items() if k != "repo"}

  try:
    parsed = ConfigFile.model_validate(parse_data)
  except ValidationError as e:
    raise ValueError(_fmt_validation_error(e, config_path)) from e

  errors = _validate_config(parsed)
  if errors:
    raise ValueError(f"config {config_path}: not valid\n  " + "\n  ".join(errors))

  def ep(p: str) -> Path:
    return _expand_path(p, config_dir, kelso_root)

  master_keyfile = kelso_root / CONF_DIR / MASTER_KEYFILE

  keyfile = read_keyfile(master_keyfile)
  master_key = keyfile.master_key

  if not master_key:
    logger.debug("No recovery phrase in %s", master_keyfile)

  extra_repos = _resolve_repos(repo_raw, kelso_root / REPOS_DIR, ep)

  gateway_providers: dict[str, GatewayProviderEntry] = {
    NONE_GATEWAY_PROVIDER_TAG: GatewayProviderEntry(
      kind="noop", domain=PLACEHOLDER_DOMAIN
    ),
    **parsed.gateway_provider,
  }

  host_volumes = {
    tag: HostVolume(
      tag=tag,
      path=ep(entry.path),
      readonly=entry.readonly,
      require_mount=entry.require_mount,
    )
    for tag, entry in parsed.host_volume.items()
  }

  return Config(
    config_path=config_path,
    kelso_root=kelso_root,
    master_key=master_key,
    port_base=parsed.port_base,
    subnet_pool=parsed.subnet_pool,
    route_address=parsed.route_address,
    link_address=parsed.link_address,
    default_gateway_provider=parsed.default_gateway_provider,
    gateway_providers=gateway_providers,
    extra_repos=extra_repos,
    host_volumes=host_volumes,
    backup=parsed.backup,
    kelsod=parsed.kelsod,
    dev_mode=parsed.dev_mode,
    docker_in_vm=(
      sys.platform == "darwin" if parsed.docker_in_vm is None else parsed.docker_in_vm
    ),
  )


# Settings config.toml no longer has, and what to do with one.
_DROPPED_KEYS = {
  "kelso_address": "renamed; change it to route_address",
  "repos_root": "no longer a setting; delete the line",
}


def _fmt_validation_error(e: ValidationError, source: Path) -> str:
  lines = [f"config {source}: {e.error_count()} validation error(s)"]
  for err in e.errors():
    loc = ".".join(str(p) for p in err["loc"]) or "<root>"
    if err["type"] == "extra_forbidden":
      fix = _DROPPED_KEYS.get(loc, "not a setting; check its spelling or delete it")
      lines.append(f"  {loc}: {fix}")
      continue
    msg = err["msg"]
    got = err.get("input")
    got_str = f" (got: {got!r})" if got is not None else ""
    lines.append(f"  {loc}: {msg}{got_str}")
  return "\n".join(lines)


def _validate_config(parsed: ConfigFile) -> list[str]:
  errors: list[str] = []

  if NONE_GATEWAY_PROVIDER_TAG in parsed.gateway_provider:
    errors.append(
      f"gateway_provider tag {NONE_GATEWAY_PROVIDER_TAG!r} is reserved; "
      f"remove [gateway_provider.{NONE_GATEWAY_PROVIDER_TAG}] from config.toml"
    )

  try:
    subnets(parsed.subnet_pool)
  except ValueError as e:
    errors.append(f"subnet_pool: {e}")

  if parsed.backup.schedule is not None:
    try:
      CronSchedule.parse(parsed.backup.schedule)
    except ValueError as e:
      errors.append(f"[backup] schedule: {e}")

  for tag in parsed.gateway_provider:
    try:
      validate_identifier(tag)
    except ValueError as e:
      errors.append(f"gateway_provider tag {tag!r} is not a valid name: {e}")

  try:
    parse_route_address(parsed.route_address)
  except RouteAddressError as e:
    errors.append(str(e))

  if not parsed.route_address:
    proxying = sorted(
      tag for tag, entry in parsed.gateway_provider.items() if entry.kind != "noop"
    )
    if proxying:
      errors.append(
        f"gateway_provider {proxying} need route_address to point at; set "
        f'route_address = "<an IP, or adapters such as eth0>" in config.toml'
      )

  for tag in parsed.host_volume:
    try:
      validate_identifier(tag)
    except ValueError as e:
      errors.append(f"host_volume tag {tag!r} is not a valid name: {e}")

  default = parsed.default_gateway_provider
  if not (isinstance(default, str) and default):
    errors.append(
      "default_gateway_provider must be a non-empty string tag "
      f"(or omit it for {NONE_GATEWAY_PROVIDER_TAG!r})"
    )
  else:
    known = {NONE_GATEWAY_PROVIDER_TAG, *parsed.gateway_provider}
    if default not in known:
      errors.append(
        f"default_gateway_provider {default!r} is not a configured gateway_provider; "
        f"add [gateway_provider.{default}] or set default_gateway_provider to a known tag"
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
  if os.environ.get("KELSO_ROOT"):
    path = (Path(os.environ["KELSO_ROOT"]).expanduser() / "config.toml").resolve()
    if not path.is_file():
      raise RuntimeError(
        f"KELSO_ROOT is set, but no config file exists at {path}. Run "
        f"`kelso init` to set it up there, or unset KELSO_ROOT."
      )
    logger.debug(f"Loading from {path}")
    return load_config_file(path)

  for root in ROOT_LOCATIONS:
    path = (root.expanduser() / "config.toml").resolve()
    if path.is_file():
      logger.debug(f"Loading from {path}")
      return load_config_file(path)

  searched = ", ".join(str(root.expanduser()) for root in ROOT_LOCATIONS)
  logger.warning(f"No kelso config found. Searched: {searched}")
  return None
