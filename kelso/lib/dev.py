"""Dev mode: `kelso dev` runs a bundle on a second kelso root, under var/dev.

That root is a `KelsoCtx` like a kelso host's, so a dev app is loaded, started,
configured and stopped by the code that does it for real. What dev does
differently is the `DEV` workflow and the few functions here.
"""

import ipaddress
from logging import getLogger
from pathlib import Path

from kelso.lib.app_inventory import matching
from kelso.lib.apps import AppID
from kelso.lib.bundle import app_id_from_path, is_pathlike, load_bundle
from kelso.lib.config import (
  NONE_ROUTE_PROVIDER_TAG,
  PLACEHOLDER_DOMAIN,
  Config,
  RouteProviderEntry,
  Workflow,
)
from kelso.lib.docker import docker_run_command
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import loading, remove, run
from kelso.lib.observations import AVAILABLE
from kelso.lib.spec import AppSpec
from kelso.lib.store import PORT_RANGE_SIZE

logger = getLogger("kelso.dev")

DEV_BIND = "127.0.0.1"
# Disjoint from a host's default 10.250.0.0/16; checked against its subnet_pool.
DEV_SUBNET_POOL = "10.251.0.0/16"

DEV = Workflow(
  app_label="kelso.dev",
  project_prefix="kelso_dev_",
  restarts=False,
  port_address=DEV_BIND,
  encrypts=False,
  live_bundles=True,
  path_binds=True,
  host_services=False,
  config_cmd="kelso dev config",
)


def dev_ctx(ctx: KelsoCtx) -> KelsoCtx:
  """The root dev apps run on: var/dev of `ctx`'s, with none of its apps or conf."""
  real = ctx.config
  if ipaddress.ip_network(DEV_SUBNET_POOL).overlaps(
    ipaddress.ip_network(real.subnet_pool)
  ):
    raise ValueError(
      f"subnet_pool {real.subnet_pool} in config.toml overlaps {DEV_SUBNET_POOL}, "
      f"which dev mode runs kproxy in; move subnet_pool outside it"
    )
  root = real.var_root / "dev"
  none = RouteProviderEntry(kind="noop", domain=PLACEHOLDER_DOMAIN)
  return KelsoCtx(
    Config(
      config_path=root / "config.toml",
      kelso_root=root,
      master_key="",
      port_base=_port_base(real.port_base),
      default_route_provider=NONE_ROUTE_PROVIDER_TAG,
      route_providers={NONE_ROUTE_PROVIDER_TAG: none},
      route_address=DEV_BIND,
      subnet_pool=DEV_SUBNET_POOL,
      # The one thing shared: a dev app's `kelso.admin` connection is to the
      # kelsod of the real root, as there is none for this one.
      conn_root=real.conn_root,
      workflow=DEV,
    )
  )


def _port_base(real: int) -> int:
  """Where dev's host ports start: a range clear of the one real apps are given."""
  above = real + 2 * PORT_RANGE_SIZE
  return above if above + PORT_RANGE_SIZE <= 65535 else real - 2 * PORT_RANGE_SIZE


def dev_app_id(raw: str, dev: KelsoCtx) -> AppID:
  """The dev app a bundle path, an app id or its last part stands for."""
  if is_pathlike(raw):
    return app_id_from_path(Path(raw).expanduser().resolve())
  found = matching(raw, dev.inventory.loaded | set(dev.inventory.origins))
  if not found:
    raise ValueError(f"No dev app matching {raw!r}; `kelso dev ps` lists them")
  if len(found) > 1:
    raise ValueError(f"{raw!r} matches several dev apps: {', '.join(found)}")
  return found[0]


def dev_spec(app: AppID, dev: KelsoCtx) -> AppSpec:
  """The manifest as its source has it now, or as last started if that is gone."""
  source = dev.loaded_origin(app)
  if source is not None and source.exists():
    return load_bundle(source).app_spec()
  spec = dev.loaded_spec(app)
  if spec is None:
    raise ValueError(
      f"No bundle found for dev app {app}; pass the path to its .klso bundle"
    )
  return spec


def dev_start(
  app: AppID, source: Path, dev: KelsoCtx, *, foreground: bool = False
) -> loading.LoadResult:
  """Load `source` afresh and start it, or leave the `up` to `dev_foreground`."""
  with dev.locked(f"dev start {app}", app):
    if dev_stop(app, dev):
      logger.info("Stopped the dev %s that was running", app)
    loading.load(app, source, dev, version_change=True)
    if foreground:
      return run.prepare_start(app, dev)[0]
    return run.start(app, dev)


def dev_foreground(app: AppID, dev: KelsoCtx) -> int:
  """Run a prepared dev app attached to this terminal, then take it down."""
  try:
    result = docker_run_command(
      ["compose", "up"],
      cwd=dev.loaded_paths(app).run_path,
      json_output=False,
      check=False,
      env=run.compose_env(app, dev),
    )
  finally:
    try:
      run.stop(app, dev)
    except ValueError as e:
      logger.error("dev: leaving containers behind, `compose down` failed: %s", e)
  return result.returncode


def dev_stop(app: AppID, dev: KelsoCtx) -> bool:
  """Whether the dev app had containers to take down."""
  if not dev.run_state(app).containers:
    return False
  run.stop(app, dev)
  return True


def dev_clear(app: AppID, dev: KelsoCtx) -> bool:
  """Whether there was anything of the dev app's to delete."""
  if dev.app_state(app) == AVAILABLE:
    return False
  remove.rm(remove.removal_plan(app, dev, mode=remove.PURGE), dev)
  return True
