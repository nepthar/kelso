import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from kelso.lib import kproxy
from kelso.lib.apps import AppID
from kelso.lib.docker import (
  DockerImage,
  container_images,
  image_id,
  list_images,
)
from kelso.lib.image_pins import (
  IMAGE_PINS_META,
  canonical_ref_key,
  load_valid_pins,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import AppObservation
from kelso.lib.restic import RESTIC_IMAGE
from kelso.lib.rootfs import ROOTFS_IMAGE

TEMP_KINDS = ("temp", "logs")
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
  pinned_keys: set[tuple[str, str]] = set()
  pinned_ids: set[str] = set()
  for raw_id in ctx.config.run_root.iterdir() if ctx.config.run_root.is_dir() else ():
    spec = ctx.loaded_spec(raw_id.name)
    if spec is None:
      continue
    named |= {_normal(unit.image) for unit in spec.run_units.values()}
    store = ctx.existing_app_store(spec.app)
    if store is None:
      continue
    for pin in load_valid_pins(store.get_meta(IMAGE_PINS_META), spec).values():
      pinned_keys.add(pin.canonical_key)
      if local_id := image_id(pin.resolved):
        pinned_ids.add(local_id.removeprefix("sha256:")[:12])
  used = container_images()
  keep = named | {_normal(ref) for ref in used}
  # A reference pinned by digest keeps every tag of its repository.
  pinned = {ref.split("@")[0] for ref in keep if "@" in ref}

  unused = []
  for image in list_images():
    if any(ref in keep or ref.rpartition(":")[0] in pinned for ref in image.refs):
      continue
    if any(canonical_ref_key(d) in pinned_keys for d in image.digests):
      continue
    short_id = image.id.removeprefix("sha256:")[:12]
    if short_id in pinned_ids:
      continue
    if any(ref.removeprefix("sha256:")[:12] == short_id for ref in used):
      continue
    unused.append(image)
  return unused


def _normal(ref: str) -> str:
  for prefix in ("docker.io/library/", "docker.io/"):
    ref = ref.removeprefix(prefix)
  if "@" in ref or ":" in ref.rpartition("/")[2]:
    return ref
  return f"{ref}:latest"
