"""Finds loaded apps whose images have a newer build in their registry. Nothing
is pulled: what an app runs stays as it was until `kelso update` pulls it.
"""

import logging

from kelso.lib.apps import AppID
from kelso.lib.docker import DockerError, DockerTimeout, registry_digest
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import NEWER_IMAGES
from kelso.lib.resolved_images import image_digest, load_resolved_images

logger = logging.getLogger("kelso.image_check")


def check_images(ctx: KelsoCtx) -> dict[AppID, list[str]]:
  remote_by_image: dict[str, str | None] = {}
  found: dict[AppID, list[str]] = {}
  for app in sorted(ctx.inventory.loaded):
    try:
      spec = ctx.loaded_spec(app)
    except ValueError as e:
      logger.warning("Skipped %s: %s", app, e)
      continue
    if spec is None or (store := ctx.existing_app_store(app)) is None:
      continue
    installed = store.list_resolved_images()
    resolved = load_resolved_images(installed, spec)
    before = set(store.get_meta(NEWER_IMAGES) or [])
    newer: set[str] = set()
    for name, ref in resolved.items():
      image = spec.run_units[name].image
      if "@" in image:
        continue
      if image not in remote_by_image:
        remote_by_image[image] = _remote_digest(image)
      remote = remote_by_image[image]
      is_newer = image in before if remote is None else remote != image_digest(ref)
      if is_newer:
        newer.add(image)
    now = sorted(newer)
    if newer != before:
      with ctx.app_lock(app, "image-check") as write_store:
        # An update or purge can finish while the registry is answering.
        if (
          ctx.readable_spec(app) != spec
          or write_store.list_resolved_images() != installed
          or set(write_store.get_meta(NEWER_IMAGES) or []) != before
        ):
          continue
        write_store.set_meta(NEWER_IMAGES, now or None)
    if now:
      found[app] = now
  return found


def _remote_digest(image: str) -> str | None:
  try:
    return registry_digest(image)
  except (DockerError, DockerTimeout, OSError, ValueError) as e:
    logger.warning("Could not check %s for a newer build: %s", image, e)
    return None
