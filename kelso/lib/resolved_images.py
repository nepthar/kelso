"""Immutable registry digest resolution for app run units."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from logging import getLogger

from kelso.lib.docker import (
  DockerError,
  image_exists,
  is_valid_digest,
  pull_image,
  registry_digest,
)
from kelso.lib.logtab import LogTab
from kelso.lib.spec import AppRunUnit, AppSpec

logger = getLogger("kelso.resolved_images")

RESOLVED_IMAGES_PREFIX = "meta/images/"
_DOCKER_HUB_HOSTS = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})


def split_image_ref(ref: str) -> tuple[str, str | None, str | None]:
  name, sep, digest = ref.partition("@")
  digest_val = digest if sep else None
  slash = name.rfind("/")
  colon = name.rfind(":")
  if colon > slash:
    return name[:colon], name[colon + 1 :], digest_val
  return name, None, digest_val


def canonical_repo(repo: str) -> str:
  if "/" not in repo:
    return f"docker.io/library/{repo}"
  first, rest = repo.split("/", 1)
  if first in _DOCKER_HUB_HOSTS:
    return f"docker.io/{rest}" if "/" in rest else f"docker.io/library/{rest}"
  if "." in first or ":" in first or first == "localhost":
    return repo
  return f"docker.io/{repo}"


def canonical_ref_key(ref: str) -> tuple[str, str] | None:
  repo, _, digest = split_image_ref(ref)
  if not repo or digest is None or not is_valid_digest(digest):
    return None
  return canonical_repo(repo), digest


def image_digest(ref: str) -> str:
  return ref.partition("@")[2]


def unit_pull_policy(unit: AppRunUnit) -> str:
  return str(unit.compose_extra.get("pull_policy", "")).lower()


def unit_never_pulls(unit: AppRunUnit) -> bool:
  return unit_pull_policy(unit) in ("never", "build") or "build" in unit.compose_extra


@dataclass(frozen=True)
class ImageChange:
  unit: str
  declared: str
  before: str | None
  after: str | None

  def format(self) -> str:
    old = _short_digest(self.before) if self.before else "(unresolved)"
    new = _short_digest(self.after) if self.after else "(unresolved)"
    if self.before and self.after and old == new:
      old_decl = self.before.partition("@")[0]
      new_decl = self.after.partition("@")[0]
      return f"~ {self.unit}: {old_decl} → {new_decl} ({new})"
    return f"~ {self.unit} ({self.declared}): {old} → {new}"


def _short_digest(ref: str) -> str:
  return image_digest(ref)[:19] + "…"


def diff_resolved_images(
  before: Mapping[str, str], after: Mapping[str, str]
) -> tuple[ImageChange, ...]:
  changes: list[ImageChange] = []
  for unit in sorted(before.keys() | after.keys()):
    old_ref, new_ref = before.get(unit), after.get(unit)
    if old_ref == new_ref:
      continue
    active = new_ref if new_ref is not None else before[unit]
    changes.append(
      ImageChange(
        unit=unit, declared=active.partition("@")[0], before=old_ref, after=new_ref
      )
    )
  return tuple(changes)


def _matches_declared(resolved: str, declared: str) -> bool:
  return (
    resolved == declared if "@" in declared else resolved.partition("@")[0] == declared
  )


def load_resolved_images(resolved: Mapping[str, str], spec: AppSpec) -> dict[str, str]:
  return {
    unit: ref
    for unit, ref in resolved.items()
    if (run_unit := spec.run_units.get(unit)) is not None
    and not unit_never_pulls(run_unit)
    and canonical_ref_key(ref) is not None
    and _matches_declared(ref, run_unit.image)
  }


def validate_resolved_images(
  resolved: Mapping[str, str], spec: AppSpec, *, complete: bool = False
) -> None:
  for unit, ref in resolved.items():
    if canonical_ref_key(ref) is None:
      raise ValueError(
        f"Invalid resolved image for unit {unit!r}: {ref!r} must include a valid "
        "@sha256 digest"
      )
    run_unit = spec.run_units.get(unit)
    if run_unit is None:
      raise ValueError(
        f"Resolved image for unit {unit!r} does not match any run unit in {spec.app}"
      )
    if unit_never_pulls(run_unit):
      raise ValueError(
        f"Unit {unit!r} in {spec.app} does not pull images and cannot have a "
        "resolved image"
      )
    if not _matches_declared(ref, run_unit.image):
      raise ValueError(
        f"Resolved image for unit {unit!r} ({ref}) does not match "
        f"manifest image {run_unit.image!r}"
      )
  if complete:
    missing = [
      name
      for name, run_unit in sorted(spec.run_units.items())
      if not unit_never_pulls(run_unit) and name not in resolved
    ]
    if missing:
      raise ValueError(
        f"Missing resolved image(s) for {spec.app}: {', '.join(missing)}"
      )


def read_resolved_from_logtab(text: str, spec: AppSpec) -> dict[str, str]:
  resolved: dict[str, str] = {}
  for key, entry in LogTab.parse_lines(text.splitlines()).items():
    if not key.startswith(RESOLVED_IMAGES_PREFIX):
      continue
    val = json.loads(entry.value)
    if not isinstance(val, str):
      raise ValueError(f"Invalid resolved image for {key!r}: expected a string")
    resolved[key[len(RESOLVED_IMAGES_PREFIX) :]] = val
  validate_resolved_images(resolved, spec)
  return with_explicit_digests(resolved, spec)


def explicit_digest_ref(image: str) -> str | None:
  repo, _, digest = split_image_ref(image)
  if digest is None:
    return None
  if not repo or not is_valid_digest(digest):
    raise ValueError(f"Image {image!r} has an invalid digest")
  return image


def with_explicit_digests(resolved: Mapping[str, str], spec: AppSpec) -> dict[str, str]:
  complete = dict(resolved)
  for unit_name, unit in spec.run_units.items():
    if unit_never_pulls(unit) or unit_name in complete:
      continue
    if ref := explicit_digest_ref(unit.image):
      complete[unit_name] = ref
  return complete


def resolve_and_pull_image(image: str) -> str:
  resolved = explicit_digest_ref(image) or f"{image}@{registry_digest(image)}"
  if not image_exists(resolved):
    logger.info("Pulling %s", resolved)
    pull_image(resolved)
  return resolved


def resolve_images_for_load(
  spec: AppSpec,
  existing_raw: Mapping[str, str] = {},
) -> dict[str, str]:
  existing = load_resolved_images(existing_raw, spec)
  resolved: dict[str, str] = {}
  pulled: dict[str, str] = {}

  for unit_name, unit in spec.run_units.items():
    if unit_never_pulls(unit):
      continue
    if (
      unit_pull_policy(unit) != "always"
      and (kept := existing.get(unit_name)) is not None
      and image_exists(kept)
    ):
      resolved[unit_name] = kept
      continue
    if unit.image not in pulled:
      pulled[unit.image] = resolve_and_pull_image(unit.image)
    resolved[unit_name] = pulled[unit.image]
  return resolved


def ensure_restored_images(spec: AppSpec, resolved: Mapping[str, str]) -> None:
  fetched: set[str] = set()
  for unit_name, ref in sorted(resolved.items()):
    if ref in fetched or image_exists(ref):
      continue
    try:
      logger.info("Pulling resolved image %s for %s", ref, unit_name)
      pull_image(ref)
    except DockerError as e:
      raise ValueError(
        f"Cannot restore {spec.app}: unit {unit_name!r} needs resolved image "
        f"{ref}, which could not be fetched from the registry. "
        f"Nothing was changed.\n{e}"
      ) from e
    fetched.add(ref)
