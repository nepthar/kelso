import shlex

from kelso.lib import config_edit
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.rootfs import run_as_root
from kelso.lib.volumes import ORPHANED, volumes_on_disk
from kelso.operations._common import logger


def remove_orphaned_volume(app_id: AppID, name: str, ctx: KelsoCtx) -> None:
  with ctx.locked(f"volume rm {app_id} {name}", app_id):
    orphans = [
      v
      for v in volumes_on_disk(ctx)
      if v.app_id == app_id and v.name == name and v.use == ORPHANED
    ]
    if not orphans:
      raise ValueError(
        f"{app_id} has no orphaned volume {name!r}; only a volume its manifest "
        f"no longer names can be removed this way"
      )
    for volume in orphans:
      run_as_root(
        f"remove the orphaned volume {volume.path}",
        f"rm -rf -- {shlex.quote(str(volume.path.resolve()))}",
        [volume.path.parent],
      )
      logger.info("Removed orphaned %s volume %s of %s", volume.kind, name, app_id)


def add_host_volume(
  ctx: KelsoCtx,
  tag: str,
  path: str,
  *,
  readonly: bool = False,
  require_mount: bool = False,
) -> None:
  with ctx.kelso_lock("host-volume"):
    config_edit.add_host_volume(
      ctx, tag, path, readonly=readonly, require_mount=require_mount
    )


def set_host_volume(
  ctx: KelsoCtx,
  tag: str,
  path: str,
  *,
  readonly: bool = False,
  require_mount: bool = False,
) -> None:
  with ctx.kelso_lock("host-volume"):
    config_edit.set_host_volume(
      ctx, tag, path, readonly=readonly, require_mount=require_mount
    )


def remove_host_volume(ctx: KelsoCtx, tag: str) -> None:
  with ctx.kelso_lock("host-volume"):
    config_edit.remove_host_volume(ctx, tag)
