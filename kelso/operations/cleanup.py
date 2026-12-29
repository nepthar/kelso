import shlex
from pathlib import Path

from kelso.lib.apps import AppID
from kelso.lib.cleanup import TEMP_KINDS, CleanupPlan, Reclaim
from kelso.lib.docker import (
  DockerError,
  DockerImage,
  remove_image,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.metric import record_app_volume_sizes
from kelso.lib.observations import observe
from kelso.lib.rootfs import run_as_root
from kelso.operations._common import logger
from kelso.operations.rm import TEMP, removal_plan, rm


def cleanup(plan: CleanupPlan, ctx: KelsoCtx) -> None:
  for item in plan.items:
    try:
      _reclaim(item, ctx)
    except (ValueError, DockerError) as e:
      logger.warning("Skipped %s %s: %s", item.kind, item.app or item.detail, e)


def _reclaim(item: Reclaim, ctx: KelsoCtx) -> None:
  by = f"cleanup {item.kind}"
  match item:
    case Reclaim(
      kind="incomplete restore", app=AppID() as app, target=Path() as folder
    ):
      with ctx.app_lock(app, by):
        _remove_incomplete(folder)
    case Reclaim(kind="temp and logs", app=AppID() as app):
      with ctx.locked(by, app):
        rm(removal_plan(app, ctx, mode=TEMP), ctx)
        record_app_volume_sizes(ctx, app, TEMP_KINDS)
    case Reclaim(kind="routes", app=AppID() as app):
      with ctx.locked(by, app):
        if not observe(app, ctx).orphaned_routes:
          raise ValueError("it is in use again")
        ctx.kelso_db.purge_app(app)
        logger.info("Released the routes of %s", app)
    case Reclaim(kind="image", target=DockerImage() as image):
      with ctx.kelso_lock(by):
        remove_image(image)
        logger.info("Removed image %s", item.detail)


def _remove_incomplete(folder: Path) -> None:
  if folder.exists():
    # Restic restored it as root.
    run_as_root(
      f"remove {folder}",
      f"rm -rf -- {shlex.quote(str(folder.resolve()))}",
      [folder.parent],
    )
    logger.info("Removed what an interrupted restore left at %s", folder)
