import shlex

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.rootfs import run_as_root
from kelso.lib.volumes import ORPHANED, volumes_on_disk
from kelso.operations._common import logger


def remove_orphaned_volume(app_id: AppID, name: str, ctx: KelsoCtx) -> None:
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
