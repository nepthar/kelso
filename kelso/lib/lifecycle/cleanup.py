import os
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from kelso.lib import kproxy
from kelso.lib.apps import AppID
from kelso.lib.docker import (
  DockerError,
  DockerImage,
  container_images,
  list_images,
  remove_image,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle._common import logger
from kelso.lib.lifecycle.rm import TEMP, TEMP_KINDS, removal_plan, rm
from kelso.lib.lifecycle.rootfs import ROOTFS_IMAGE, run_as_root
from kelso.lib.metric import record_app_volume_sizes
from kelso.lib.observations import AppObservation, observe
from kelso.lib.restic import RESTIC_IMAGE
from kelso.lib.run_layout import build_repo, build_tag

Kind = Literal["incomplete restore", "image", "temp and logs", "routes"]


@dataclass(frozen=True)
class Reclaim:
  kind: Kind
  app: AppID | None
  target: Path | DockerImage | None
  size: int | None

  @property
  def detail(self) -> str:
    match self.target:
      case DockerImage(refs=refs, id=image_id):
        return ", ".join(refs) or image_id
      case Path() as path:
        return str(path)
    return "port and subdomain" if self.kind == "routes" else ""


@dataclass(frozen=True)
class CleanupPlan:
  items: tuple[Reclaim, ...]
  skipped: tuple[Reclaim, ...] = ()

  @property
  def size(self) -> int:
    return sum(item.size or 0 for item in self.items)


UNUSED = "unused"
TEMP_AND_LOGS = "temp"
What = Literal["unused", "temp"]


def cleanup_plan(ctx: KelsoCtx, what: What, *, app: AppID | None = None) -> CleanupPlan:
  return _plan(ctx, what, ctx.observations(), app)


def cleanup_plans(ctx: KelsoCtx) -> dict[What, CleanupPlan]:
  observations = ctx.observations()
  return {
    what: _plan(ctx, what, observations, None) for what in (UNUSED, TEMP_AND_LOGS)
  }


def _plan(
  ctx: KelsoCtx, what: What, observations: tuple[AppObservation, ...], app: AppID | None
) -> CleanupPlan:
  if what == TEMP_AND_LOGS:
    items, skipped = _temp_and_logs(ctx, observations)
  else:
    items, skipped = _incomplete_restores(ctx), []
    items += [
      Reclaim("routes", o.app_id, None, None) for o in observations if o.orphaned_routes
    ]
    if app is None:
      items += [
        Reclaim("image", None, image, image.size) for image in _unused_images(ctx)
      ]
  if app is not None:
    items = [i for i in items if i.app == app]
    skipped = [i for i in skipped if i.app == app]
  return CleanupPlan(tuple(items), tuple(skipped))


def _temp_and_logs(
  ctx: KelsoCtx, observations: tuple[AppObservation, ...]
) -> tuple[list[Reclaim], list[Reclaim]]:
  recorded = _recorded_temp_sizes(ctx)
  roots = ctx.config.volume_roots
  items: list[Reclaim] = []
  skipped: list[Reclaim] = []
  for observation in observations:
    held = observation.app_id
    if observation.loaded and any(
      _has_files(roots[kind] / held) for kind in TEMP_KINDS
    ):
      item = Reclaim("temp and logs", held, None, recorded.get(held))
      (skipped if observation.running_count else items).append(item)
  return items, skipped


def _has_files(folder: Path) -> bool:
  if not folder.is_dir():
    return False
  unreadable: list[OSError] = []
  for _, _, files in os.walk(folder, onerror=unreadable.append):
    if files:
      return True
  # A folder kelso cannot read, such as one a container made as root, may hold files.
  return bool(unreadable)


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


def _incomplete_restores(ctx: KelsoCtx) -> list[Reclaim]:
  root = ctx.config.temp_root / "restore"
  if not root.is_dir():
    return []
  return [
    Reclaim("incomplete restore", AppID(entry.name), entry, None)
    for entry in sorted(root.iterdir())
    if entry.is_dir()
  ]


def _recorded_temp_sizes(ctx: KelsoCtx) -> dict[str, int]:
  sizes: dict[str, int] = {}
  for key, entry in ctx.metrics_db.latest("gauge/volume_size_bytes/").items():
    _, _, app, kind, _ = key.split("/", 4)
    if kind in ("temp", "logs"):
      sizes[app] = sizes.get(app, 0) + int(float(entry.value))
  return sizes


def _unused_images(ctx: KelsoCtx) -> list[DockerImage]:
  # Kelso's own: the root-filesystem helper, restic (which `image ls` names by
  # tag even though kelso pins it by digest), and the current kproxy image.
  named = {_normal(ROOTFS_IMAGE), _normal(RESTIC_IMAGE.partition("@")[0])}
  if (source := kproxy.source_dir()) is not None:
    named.add(_normal(kproxy.image_tag(source)))
  # Any tag of these is kept.
  repos = set()
  for raw_id in ctx.config.run_root.iterdir() if ctx.config.run_root.is_dir() else ():
    spec = ctx.loaded_spec(raw_id.name)
    if spec is None:
      continue
    root = ctx.dev_source(spec.app) or ctx.loaded_paths(spec.app).bundle_path_in_run
    for name, unit in spec.run_units.items():
      if unit.image is not None:
        named.add(_normal(unit.image))
        continue
      try:
        named.add(build_tag(spec.app, name, root / str(unit.build)))
      except ValueError:
        repos.add(build_repo(spec.app, name))
  used = container_images()
  keep = named | {_normal(ref) for ref in used}
  # A reference pinned by digest keeps every tag of its repository.
  pinned = repos | {ref.split("@")[0] for ref in keep if "@" in ref}

  unused = []
  for image in list_images():
    if any(ref in keep or ref.rpartition(":")[0] in pinned for ref in image.refs):
      continue
    if any(ref.removeprefix("sha256:")[:12] == image.id[:12] for ref in used):
      continue
    unused.append(image)
  return unused


def _normal(ref: str) -> str:
  for prefix in ("docker.io/library/", "docker.io/"):
    ref = ref.removeprefix(prefix)
  if "@" in ref or ":" in ref.rpartition("/")[2]:
    return ref
  return f"{ref}:latest"
