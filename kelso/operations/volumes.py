import shlex

from kelso.lib import config_edit
from kelso.lib.apps import AppID
from kelso.lib.config import expand_path
from kelso.lib.kelso import KelsoCtx
from kelso.lib.rootfs import run_as_root
from kelso.lib.util import validate_identifier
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


def _check_path(ctx: KelsoCtx, raw: str, *, require_mount: bool) -> None:
  resolved = expand_path(raw, ctx.config.config_path.parent, ctx.config.kelso_root)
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


def add_host_volume(
  ctx: KelsoCtx,
  tag: str,
  path: str,
  *,
  readonly: bool = False,
  require_mount: bool = False,
) -> None:
  with ctx.kelso_lock(f"host-volume add {tag}"):
    validate_identifier(tag)
    if tag in ctx.config.host_volumes:
      raise ValueError(
        f"Host volume {tag!r} already exists ({ctx.config.host_volumes[tag].path}). "
        f"Change it with `kelso system host-volume --set {tag}=<path>`."
      )
    _write_volume(ctx, tag, path, readonly=readonly, require_mount=require_mount)


def set_host_volume(
  ctx: KelsoCtx,
  tag: str,
  path: str,
  *,
  readonly: bool = False,
  require_mount: bool = False,
) -> None:
  with ctx.kelso_lock(f"host-volume set {tag}"):
    if tag not in ctx.config.host_volumes:
      known = ", ".join(sorted(ctx.config.host_volumes)) or "(none)"
      raise ValueError(
        f"No host volume {tag!r}; known tags: {known}. "
        f"Add it with `kelso system host-volume --add {tag}=<path>`."
      )
    _write_volume(ctx, tag, path, readonly=readonly, require_mount=require_mount)


def remove_host_volume(ctx: KelsoCtx, tag: str) -> None:
  with ctx.kelso_lock(f"host-volume rm {tag}"):
    if tag not in ctx.config.host_volumes:
      known = ", ".join(sorted(ctx.config.host_volumes)) or "(none)"
      raise ValueError(f"No host volume {tag!r}; known tags: {known}")
    with config_edit.edit_config(ctx) as document:
      del config_edit.host_volumes(document)[tag]


def _write_volume(
  ctx: KelsoCtx, tag: str, path: str, *, readonly: bool, require_mount: bool
) -> None:
  _check_path(ctx, path, require_mount=require_mount)
  flags = {"readonly": readonly, "require_mount": require_mount}
  with config_edit.edit_config(ctx) as document:
    config_edit.host_volumes(document)[tag] = config_edit.entry_table(
      path=path, **{name: True for name, on in flags.items() if on}
    )
