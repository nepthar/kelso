"""Finds loaded apps whose images have a newer build in their registry.

It only asks the registry: nothing is pulled, so what an app runs, and what a
restart would run, stays as it was until `kelso update` pulls it.
"""

import logging
import subprocess

from kelso.lib.apps import AppID
from kelso.lib.docker import DockerError, has_buildx, local_digests, registry_digest
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import NEWER_IMAGES

logger = logging.getLogger("kelso.image_check")


def check_images(ctx: KelsoCtx) -> dict[AppID, list[str]]:
  """Record, per loaded app, the images with a newer build; return them."""
  if not has_buildx():
    logger.warning(
      "Skipped checking images for newer builds: docker buildx is not "
      "installed. Install docker's buildx plugin (`docker-buildx-plugin`, or "
      "`docker-buildx` alongside Ubuntu's `docker.io`)."
    )
    return {}
  by_app: dict[AppID, set[str]] = {}
  for app in sorted(ctx.inventory.loaded):
    try:
      spec = ctx.loaded_spec(app)
    except ValueError as e:
      logger.warning("Skipped %s: %s", app, e)
      continue
    if spec is not None:
      by_app[app] = {unit.image for unit in spec.run_units.values()}

  newer: dict[str, bool | None] = {}
  for image in sorted(set().union(*by_app.values())):
    newer[image] = _is_newer(image)

  found = {}
  for app, images in by_app.items():
    store = ctx.existing_app_store(app)
    if store is None:
      continue
    before = set(store.get_meta(NEWER_IMAGES) or [])
    # A registry that could not be asked leaves what the last check found.
    now = sorted(i for i in images if newer[i] or (newer[i] is None and i in before))
    if now != sorted(before):
      store.set_meta(NEWER_IMAGES, now or None)
    if now:
      found[app] = now
  return found


def _is_newer(image: str) -> bool | None:
  if "@" in image:
    return False
  local = local_digests(image)
  if not local:
    return False
  try:
    remote = registry_digest(image)
  except (DockerError, subprocess.TimeoutExpired, OSError, ValueError) as e:
    logger.warning("Could not check %s for a newer build: %s", image, e)
    return None
  return remote not in local
