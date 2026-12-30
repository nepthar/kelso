"""Finds loaded apps whose images have a newer build in their registry. Nothing
is pulled: what an app runs stays as it was until `kelso update` pulls it.
"""

import logging

from kelso.lib.apps import AppID
from kelso.lib.docker import DockerError, DockerTimeout, registry_digest
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import NEWER_IMAGES
from kelso.lib.resolved_images import (
  image_digest,
  is_valid_digest,
  load_resolved_images,
  unit_never_pulls,
)
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStore

logger = logging.getLogger("kelso.image_check")


def check_images(ctx: KelsoCtx) -> dict[AppID, list[str]]:
  loaded: list[tuple[AppID, AppSpec, AppStore, dict[str, str]]] = []
  for app in sorted(ctx.inventory.loaded):
    try:
      spec = ctx.loaded_spec(app)
    except ValueError as e:
      logger.warning("Skipped %s: %s", app, e)
      continue
    store = ctx.existing_app_store(app) if spec is not None else None
    if spec is None or store is None:
      continue
    resolved = load_resolved_images(store.list_resolved_images(), spec)
    loaded.append((app, spec, store, resolved))

  to_query: set[str] = {
    unit.image
    for _, spec, _, resolved in loaded
    for unit_name, unit in spec.run_units.items()
    if unit_name in resolved and "@" not in unit.image and not unit_never_pulls(unit)
  }
  remote_by_image = {image: _remote_digest(image) for image in sorted(to_query)}

  found: dict[AppID, list[str]] = {}
  for app, spec, store, resolved in loaded:
    before = set(store.get_meta(NEWER_IMAGES) or [])
    now_set: set[str] = set()
    for unit_name, unit in spec.run_units.items():
      if "@" in unit.image or unit_never_pulls(unit):
        continue
      ref = resolved.get(unit_name)
      if ref is None:
        continue
      remote = remote_by_image.get(unit.image)
      is_newer = (
        remote != image_digest(ref) if remote is not None else unit.image in before
      )
      if is_newer:
        now_set.add(unit.image)
    now = sorted(now_set)
    if now != sorted(before):
      store.set_meta(NEWER_IMAGES, now or None)
    if now:
      found[app] = now
  return found


def _remote_digest(image: str) -> str | None:
  try:
    digest = registry_digest(image)
  except (DockerError, DockerTimeout, OSError, ValueError) as e:
    logger.warning("Could not check %s for a newer build: %s", image, e)
    return None
  if not is_valid_digest(digest):
    logger.warning("Registry returned an invalid digest for %s: %r", image, digest)
    return None
  return digest
