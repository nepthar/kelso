import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from kelso.lib.apps import AppID, record_app_status
from kelso.lib.cleanup import TEMP_KINDS
from kelso.lib.kelso import KelsoCtx
from kelso.lib.rootfs import run_as_root
from kelso.lib.store import FAILURE, ROUTES_UNPUBLISHED, STOPPED_BY_OPERATOR
from kelso.operations._common import container_recovery_message, logger
from kelso.operations.routes import take_down_routes
from kelso.operations.run import stop

# Deleting config while keeping data regenerates an app's secrets against a
# database initialised with the old ones, and it comes back as an app that no
# longer starts. So config only ever goes with the data, in PURGE.
RemovalMode = Literal["unload", "rm", "temp", "reset", "purge"]

# Stop it and remove the loaded copy under var/run. Nothing else.
UNLOAD: RemovalMode = "unload"
# Of a stopped app: the loaded copy, and its temp and logs volumes.
RM: RemovalMode = "rm"
# Of a stopped app: empty its temp and logs volumes. It stays loaded.
TEMP: RemovalMode = "temp"
# Of a stopped app: the loaded copy and every volume, keeping its config, so it
# next starts as if just loaded.
RESET: RemovalMode = "reset"
# Of a stopped app: everything kelso holds for it -- the loaded copy, every
# volume, its config and secrets, and its routes and host ports.
PURGE: RemovalMode = "purge"


_ALL_KINDS = ("data", "bulk", "temp", "logs")

_ACTIONS: dict[str, str] = {
  UNLOAD: "unloaded",
  RM: "removed",
  TEMP: "cleared-temp",
  RESET: "reset",
  PURGE: "purged",
}


@dataclass(frozen=True)
class RemovalPlan:
  app_id: AppID
  mode: RemovalMode
  run_path: Path | None
  config_path: Path | None
  # Emptied in place when the app stays loaded: its bind mounts must still resolve.
  volume_paths: tuple[Path, ...]
  host_paths: tuple[Path, ...]
  stop_first: bool

  @property
  def purges(self) -> bool:
    return self.mode == PURGE

  @property
  def empties(self) -> bool:
    return self.mode == TEMP


def removal_plan(app_id: AppID, ctx: KelsoCtx, *, mode: RemovalMode) -> RemovalPlan:
  state = ctx.run_state(app_id)
  if state.containers and not state.compose_exists:
    raise ValueError(container_recovery_message(state))
  if mode != UNLOAD and state.running_count:
    raise ValueError(f"App {app_id} is running; run `kelso stop {app_id}` first")

  host_paths: tuple[Path, ...] = ()
  config_path = ctx.config.app_config_path(app_id)
  if config_path.is_file():
    binds = ctx.app_store(app_id).list_binds()
    host_paths = tuple(
      ctx.config.host_volumes[tag].path
      for tag in binds.values()
      if tag in ctx.config.host_volumes
    )

  kinds = {UNLOAD: (), RM: TEMP_KINDS, TEMP: TEMP_KINDS}.get(mode, _ALL_KINDS)
  roots = ctx.config.volume_roots
  volumes = tuple(roots[k] / app_id for k in kinds if (roots[k] / app_id).is_dir())
  unloads = mode in (UNLOAD, RM, RESET, PURGE)

  return RemovalPlan(
    app_id=app_id,
    mode=mode,
    run_path=state.run_path if unloads else None,
    config_path=config_path if mode == PURGE and config_path.is_file() else None,
    volume_paths=volumes,
    host_paths=host_paths,
    stop_first=unloads and state.compose_exists and bool(state.containers),
  )


def rm(plan: RemovalPlan, ctx: KelsoCtx) -> None:
  app_id = plan.app_id
  with ctx.locked(f"{plan.mode} {app_id}", app_id):
    if plan.stop_first:
      logger.info("Stopping %s", app_id)
      stop(app_id, ctx)

    if plan.run_path is not None:
      take_down_routes(app_id, ctx)

    if plan.run_path is not None and plan.run_path.exists():
      shutil.rmtree(plan.run_path)
      logger.info("Removed run directory %s", plan.run_path)

    if plan.config_path is not None and plan.config_path.is_file():
      plan.config_path.unlink()
      ctx.reload_app_store(app_id)
      logger.info("Removed config %s", plan.config_path)

    if plan.empties:
      _empty_volumes(app_id, plan.volume_paths)
    else:
      _remove_volumes(app_id, plan.volume_paths)

    if plan.purges:
      ctx.write_kelso_db().purge_app(app_id)

    if ctx.existing_app_store(app_id) is not None and plan.run_path is not None:
      ctx.write_app_store(app_id).clear_flags(
        STOPPED_BY_OPERATOR, FAILURE, ROUTES_UNPUBLISHED
      )

    # The activity log outlives the app, so close out its trail.
    record_app_status(_ACTIONS[plan.mode], app_id, ctx)


def _remove_volumes(app_id: AppID, paths: tuple[Path, ...]) -> None:
  existing = [path.resolve() for path in paths if path.is_dir()]
  if not existing:
    return
  run_as_root(
    f"remove the volumes of {app_id}",
    "rm -rf -- " + " ".join(shlex.quote(str(path)) for path in existing),
    [path.parent for path in existing],
  )
  for path in existing:
    logger.info("Removed volume %s", path)


def _empty_volumes(app_id: AppID, paths: tuple[Path, ...]) -> None:
  volumes = [
    volume.resolve()
    for path in paths
    if path.is_dir()
    for volume in path.iterdir()
    if volume.is_dir() and not volume.is_symlink()
  ]
  if volumes:
    run_as_root(
      f"empty the volumes of {app_id}",
      "find " + " ".join(shlex.quote(str(v)) for v in volumes) + " -mindepth 1 -delete",
      volumes,
    )
  for path in paths:
    logger.info("Emptied volumes in %s", path)
