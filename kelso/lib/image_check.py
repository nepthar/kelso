"""Finds loaded apps whose images have a newer build in their registry. Nothing
is pulled: what an app runs stays as it was until `kelso update` pulls it.
"""

import logging
import subprocess

from kelso.lib.apps import AppID
from kelso.lib.docker import DockerError, has_buildx, local_digests, registry_digest
from kelso.lib.image_pins import IMAGE_PINS_META, ImagePin, load_valid_pins
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import NEWER_IMAGES
from kelso.lib.spec import AppSpec

logger = logging.getLogger("kelso.image_check")


def check_images(ctx: KelsoCtx) -> dict[AppID, list[str]]:
  if not has_buildx():
    logger.warning(
      "Skipped checking images for newer builds: docker buildx is not "
      "installed. Install docker's buildx plugin (`docker-buildx-plugin`, or "
      "`docker-buildx` alongside Ubuntu's `docker.io`)."
    )
    return {}

  loaded: list[tuple[AppID, AppSpec, dict[str, ImagePin]]] = []
  for app in sorted(ctx.inventory.loaded):
    try:
      spec = ctx.loaded_spec(app)
    except ValueError as e:
      logger.warning("Skipped %s: %s", app, e)
      continue
    if spec is None:
      continue
    store = ctx.existing_app_store(app)
    pins = (
      load_valid_pins(store.get_meta(IMAGE_PINS_META), spec)
      if store is not None
      else {}
    )
    loaded.append((app, spec, pins))

  local_cache: dict[str, set[str]] = {}
  to_query: set[str] = set()
  for _, spec, pins in loaded:
    for unit_name, unit in spec.run_units.items():
      if "@" in unit.image:
        continue
      if unit_name in pins:
        to_query.add(unit.image)
      else:
        if unit.image not in local_cache:
          local_cache[unit.image] = local_digests(unit.image)
        if local_cache[unit.image]:
          to_query.add(unit.image)

  remote_by_image: dict[str, str | None] = {}
  for image in sorted(to_query):
    remote_by_image[image] = _remote_digest(image)

  found: dict[AppID, list[str]] = {}
  for app, spec, pins in loaded:
    store = ctx.existing_app_store(app)
    if store is None:
      continue
    before = set(store.get_meta(NEWER_IMAGES) or [])
    now_set: set[str] = set()
    for unit_name, unit in spec.run_units.items():
      if "@" in unit.image:
        continue
      pin = pins.get(unit_name)
      if pin is not None:
        remote = remote_by_image.get(unit.image)
        is_newer = remote != pin.digest if remote is not None else unit.image in before
      else:
        local = local_cache.get(unit.image, set())
        if not local:
          is_newer = False
        else:
          remote = remote_by_image.get(unit.image)
          is_newer = remote not in local if remote is not None else unit.image in before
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
    return registry_digest(image)
  except (DockerError, subprocess.TimeoutExpired, OSError, ValueError) as e:
    logger.warning("Could not check %s for a newer build: %s", image, e)
    return None
