"""Dev mode: `kelso dev` runs a bundle in the dev root, a kelso root under var/dev.

`DevKelsoCtx` is that root. A dev app is loaded, started, stopped and purged by
the code that does it for a loaded app. What dev does differently is the dev
root's `Config` and the members `DevKelsoCtx` overrides, and nothing else: the
library never asks which kind of root it was given.
"""

import ipaddress
import json
import shutil
from dataclasses import dataclass
from functools import cached_property
from logging import getLogger
from pathlib import Path
from typing import Any

from kelso.lib import kproxy
from kelso.lib.apps import AppID
from kelso.lib.bundle import KelsoApp, app_id_from_path, is_pathlike, load_bundle
from kelso.lib.config import (
  NONE_ROUTE_PROVIDER_TAG,
  PLACEHOLDER_DOMAIN,
  Config,
  RouteProviderEntry,
)
from kelso.lib.configflow import ConfigField, ConfigRequest, ConfigResponse
from kelso.lib.configflow.app import (
  NETWORK_FIELD,
  VOLUME_PREFIX,
  changed_values,
  config_fields,
  network_field,
)
from kelso.lib.crypto import CryptoEngine, NoopCryptoEngine
from kelso.lib.docker import docker_run_command
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.load import LoadResult, apply_config_sets, load, set_network
from kelso.lib.lifecycle.rm import PURGE, removal_plan, rm
from kelso.lib.lifecycle.run import compose_env, logs, prepare_start, start, stop
from kelso.lib.lifecycle.updown import DEFAULT_WAIT, ensure_ready
from kelso.lib.manifest import PROXIED_MODES
from kelso.lib.observations import AVAILABLE
from kelso.lib.run_layout import AppRunData, ConfigIssue
from kelso.lib.spec import KELSO_APP_ID_LABEL, AppSpec
from kelso.lib.store import PORT_RANGE_SIZE, AppStore

logger = getLogger("kelso.dev")

DEV_LABEL = "kelso.dev"
DEV_PROJECT_PREFIX = "kelso_dev_"
DEV_CONFIG_CMD = "kelso dev config"
# Disjoint from a host's default 10.250.0.0/16; checked against its subnet_pool.
DEV_SUBNET_POOL = "10.251.0.0/16"
DEV_BIND = "127.0.0.1"


def _dev_config(real: Config) -> Config:
  if ipaddress.ip_network(DEV_SUBNET_POOL).overlaps(
    ipaddress.ip_network(real.subnet_pool)
  ):
    raise ValueError(
      f"subnet_pool {real.subnet_pool} in config.toml overlaps {DEV_SUBNET_POOL}, "
      f"which dev mode runs kproxy in; move subnet_pool outside it"
    )
  # The first port the real root can never allocate.
  port_base = real.port_base + PORT_RANGE_SIZE + 1
  if port_base + PORT_RANGE_SIZE > 65535:
    raise ValueError(
      f"port_base {real.port_base} in config.toml leaves no room above it for "
      f"dev apps, which take ports {port_base} to {port_base + PORT_RANGE_SIZE}; "
      f"lower port_base"
    )
  root = real.var_root / "dev"
  none = RouteProviderEntry(kind="noop", domain=PLACEHOLDER_DOMAIN)
  return Config(
    config_path=root / "config.toml",
    kelso_root=root,
    master_key="",
    port_base=port_base,
    default_route_provider=NONE_ROUTE_PROVIDER_TAG,
    route_providers={NONE_ROUTE_PROVIDER_TAG: none},
    route_address=DEV_BIND,
    subnet_pool=DEV_SUBNET_POOL,
    # A dev app's `kelso.admin` connection is to the real root's kelsod.
    conn_root=real.conn_root,
  )


class DevKelsoCtx(KelsoCtx):
  app_label = DEV_LABEL
  config_cmd = DEV_CONFIG_CMD
  port_binds = (DEV_BIND,)

  def __init__(self, real: Config):
    config = _dev_config(real)
    # Secrets are plain text in here.
    config.kelso_root.mkdir(parents=True, exist_ok=True)
    config.kelso_root.chmod(0o700)
    super().__init__(config)

  @cached_property
  def crypto(self) -> CryptoEngine:
    return NoopCryptoEngine()

  def compose_dict(self, spec: AppSpec, run_data: AppRunData) -> dict[str, Any]:
    compose = super().compose_dict(spec, run_data)
    compose["name"] = DEV_PROJECT_PREFIX + compose["name"]
    for service in compose["services"].values():
      service["restart"] = "no"
      labels = service.get("labels", {})
      if labels.pop(KELSO_APP_ID_LABEL, None) is not None:
        labels[DEV_LABEL] = str(spec.app)
      # Docker Desktop can lose a folder that `dev clear` deleted and this start
      # made again, and refuse to bind it. Told to create it, docker looks again.
      for mount in service.get("volumes", []):
        if "bind" in mount:
          mount["bind"] = {"create_host_path": True}
    return compose

  def host_volume_paths(
    self, spec: AppSpec, issues: list[ConfigIssue]
  ) -> dict[str, Path]:
    binds = self.app_store(spec.app).list_binds()
    paths = {}
    for name, volume in spec.volumes.items():
      if volume.kind != "host":
        continue
      bound = binds.get(name)
      fix = f"Bind with `{DEV_CONFIG_CMD} {spec.app} volume.{name}=<path>`"
      if bound is None:
        issues.append(ConfigIssue(f"volume {name}: not bound to a path", fix))
      elif not Path(bound).exists():
        issues.append(
          ConfigIssue(f"volume {name}: {bound} does not exist", fix, load_blocking=True)
        )
      else:
        paths[name] = Path(bound)
    return paths

  def freeze(self, bundle: KelsoApp, target: Path) -> None:
    if not bundle.path.is_dir():
      super().freeze(bundle, target)
      return
    # A folder's app volumes mount from the folder itself: see `live_source`.
    target.mkdir()
    shutil.copy2(bundle.path / "manifest.toml", target)

  def live_source(self, app: AppID | str) -> Path | None:
    origin = self.loaded_origin(app)
    return origin if origin is not None and origin.is_dir() else None


@dataclass(frozen=True)
class DevTraffic:
  last_run: dict[str, Any]
  decided: dict[str, str]
  mode: str


def claim_dev(app: AppID, source: Path, dev: DevKelsoCtx) -> AppStore:
  store = dev.app_store(app)
  if store.get_meta("origin") != str(source):
    store.set_meta("origin", str(source))
  return store


def resolve_dev_target(raw: str, dev: DevKelsoCtx) -> tuple[AppID, Path | None]:
  if is_pathlike(raw):
    source = Path(raw).expanduser().resolve()
    return app_id_from_path(source), source

  known = sorted(dev.config.app_config_ids())
  matches = [a for a in known if a == raw] or [
    a for a in known if a.endswith(f".{raw}")
  ]
  if not matches:
    raise ValueError(f"No dev app matching {raw!r}; `kelso dev ps` lists them")
  if len(matches) > 1:
    raise ValueError(f"{raw!r} matches several dev apps: {', '.join(matches)}")
  app = AppID(matches[0])
  return app, dev.loaded_origin(app)


def dev_spec_for(app: AppID, source: Path | None, dev: DevKelsoCtx) -> AppSpec:
  if source is not None and source.exists():
    return load_bundle(source).app_spec()
  spec = dev.loaded_spec(app)
  if spec is None:
    raise ValueError(
      f"No bundle found for dev app {app}; pass the path to its .klso bundle"
    )
  return spec


def dev_config_request(spec: AppSpec, store: AppStore) -> ConfigRequest:
  binds = store.list_binds()
  bind_fields = [
    ConfigField(
      name=f"{VOLUME_PREFIX}{name}",
      value=binds.get(name),
      desc=f"{volume.desc or f'Host volume that holds {name}'} (a path)",
    )
    for name, volume in spec.volumes.items()
    if volume.kind == "host"
  ]
  return ConfigRequest(
    title=str(spec.app),
    fields=(
      *config_fields(spec, store),
      *bind_fields,
      network_field(spec, store),
    ),
    note=spec.description,
    config_title="Dev config",
  )


def apply_dev_config(
  spec: AppSpec, response: ConfigResponse, store: AppStore
) -> list[str]:
  changed = changed_values(dev_config_request(spec, store), response)
  apply_config_sets(spec, [(n, v) for n, v in changed if "." not in n], store)
  for name, value in changed:
    if name.startswith(VOLUME_PREFIX):
      _bind(name.removeprefix(VOLUME_PREFIX), value, store)
    elif name == NETWORK_FIELD:
      set_network(spec, value, store)
  return [name for name, _ in changed]


def _bind(volname: str, raw: str, store: AppStore) -> None:
  path = Path(raw).expanduser().resolve()
  if not path.exists():
    raise ValueError(f"volume {volname}: {path} does not exist")
  store.set_bind(volname, str(path))


def dev_start(
  app: AppID, source: Path, dev: DevKelsoCtx, *, foreground: bool = False
) -> LoadResult:
  """Load `source` afresh and start it; in the foreground, stop short of `compose up`."""
  if dev_stop(app, dev):
    logger.info("Stopped the dev %s that was running", app)
  load(app, source, dev, version_change=True)
  if foreground:
    return prepare_start(app, dev)[0]
  return start(app, dev)


def dev_foreground(app: AppID, dev: DevKelsoCtx) -> int:
  """Run a prepared dev app attached to this terminal, then take it down."""
  try:
    result = docker_run_command(
      ["compose", "up"],
      cwd=dev.loaded_paths(app).run_path,
      json_output=False,
      check=False,
      env=compose_env(app, dev),
    )
  finally:
    try:
      dev_stop(app, dev)
    except ValueError as e:
      logger.error("dev: leaving containers behind, `compose down` failed: %s", e)
  return result.returncode


def dev_stop(app: AppID, dev: DevKelsoCtx) -> bool:
  if not dev.run_state(app).containers:
    return False
  stop(app, dev)
  return True


def dev_wait(app: AppID, dev: DevKelsoCtx, wait: float = DEFAULT_WAIT) -> None:
  ensure_ready(app, wait=wait, loader=dev.unit_status, logs_cmd=f"kelso dev logs {app}")


def dev_traffic(app: AppID, spec: AppSpec, dev: DevKelsoCtx) -> DevTraffic | None:
  store = dev.app_store(app)
  mode = store.get_network_mode() or spec.network_mode
  if mode not in PROXIED_MODES:
    return None
  path = dev.loaded_paths(app).run_path / kproxy.KPROXY_RUN_DIR
  try:
    last = json.loads((path / kproxy.STATS_FILE).read_text())
  except (OSError, ValueError):
    return None
  return DevTraffic(last, store.list_hosts(), mode)


def dev_logs(app: AppID, extra_args: list[str], dev: DevKelsoCtx) -> None:
  if not dev.loaded_paths(app).compose_path.is_file():
    raise ValueError(f"Dev app {app} has never started; `kelso dev start` it first")
  logs(app, extra_args, dev)


def dev_clear(app: AppID, dev: DevKelsoCtx) -> bool:
  if dev.app_state(app) == AVAILABLE:
    return False
  rm(removal_plan(app, dev, mode=PURGE), dev)
  return True
