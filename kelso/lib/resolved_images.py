"""Immutable registry digest resolution for app run units."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path

from kelso.lib.docker import (
  DockerError,
  image_id,
  pull_image,
  registry_digest,
)
from kelso.lib.logtab import LogTab
from kelso.lib.spec import AppRunUnit, AppSpec

logger = getLogger("kelso.resolved_images")

RESOLVED_IMAGES_PREFIX = "meta/images/"
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_DOCKER_HUB_HOSTS = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})


def is_valid_digest(raw: str | None) -> bool:
  return isinstance(raw, str) and bool(_DIGEST_RE.fullmatch(raw))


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
    return f"{first}/{rest}"
  return f"docker.io/{repo}"


def canonical_ref_key(ref: str) -> tuple[str, str] | None:
  repo, _, digest = split_image_ref(ref)
  if not repo or not is_valid_digest(digest):
    return None
  assert digest is not None
  return canonical_repo(repo), digest


def image_digest(ref: str) -> str:
  _, _, digest = split_image_ref(ref)
  assert digest is not None
  return digest


def unit_pull_policy(unit: AppRunUnit) -> str:
  raw = unit.compose_extra.get("pull_policy")
  return str(raw).lower() if raw else ""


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


def _short_digest(ref_or_digest: str) -> str:
  _, _, digest = split_image_ref(ref_or_digest)
  val = digest or ref_or_digest
  if val.startswith("sha256:") and len(val) > 19:
    return val[:19] + "…"
  return val


def diff_resolved_images(
  before: Mapping[str, str], after: Mapping[str, str]
) -> tuple[ImageChange, ...]:
  changes: list[ImageChange] = []
  for unit in sorted(before.keys() | after.keys()):
    old_ref, new_ref = before.get(unit), after.get(unit)
    if old_ref == new_ref:
      continue
    active = new_ref if new_ref is not None else old_ref
    assert active is not None
    changes.append(
      ImageChange(
        unit=unit, declared=active.partition("@")[0], before=old_ref, after=new_ref
      )
    )
  return tuple(changes)


def _matches_declared(resolved: str, declared: str) -> bool:
  if "@" in declared:
    return resolved == declared
  return resolved.partition("@")[0] == declared


def _validate_resolved_ref(unit: str, raw: object) -> str:
  if not isinstance(raw, str) or not raw:
    raise ValueError(f"Invalid resolved image for unit {unit!r}: expected a string")
  repo, _, digest = split_image_ref(raw)
  if not repo or not is_valid_digest(digest):
    raise ValueError(
      f"Invalid resolved image for unit {unit!r}: {raw!r} must include a valid "
      "@sha256 digest"
    )
  return raw


def parse_resolved_images(
  raw: object,
  *,
  spec: AppSpec | None = None,
  strict: bool = True,
  require_complete: bool = False,
) -> dict[str, str]:
  if raw is None:
    return {}
  if not isinstance(raw, Mapping):
    if strict:
      raise ValueError("Invalid stored resolved images: expected a mapping")
    return {}
  parsed: dict[str, str] = {}
  for unit, entry in raw.items():
    if not isinstance(unit, str) or not unit:
      if strict:
        raise ValueError("Invalid stored resolved images: unit name must be a string")
      continue
    try:
      ref = _validate_resolved_ref(unit, entry)
    except ValueError:
      if strict:
        raise
      continue
    if spec is not None:
      run_unit = spec.run_units.get(unit)
      if run_unit is None:
        if strict:
          raise ValueError(
            f"Resolved image for unit {unit!r} does not match any run unit in "
            f"{spec.app}"
          )
        continue
      if unit_never_pulls(run_unit):
        if strict:
          raise ValueError(
            f"Unit {unit!r} in {spec.app} does not pull images and cannot have a "
            f"resolved image"
          )
        continue
      if not _matches_declared(ref, run_unit.image):
        if strict:
          raise ValueError(
            f"Resolved image for unit {unit!r} ({ref}) does not match "
            f"manifest image {run_unit.image!r}"
          )
        continue
    parsed[unit] = ref
  if spec is not None and require_complete:
    missing = [
      name
      for name, run_unit in sorted(spec.run_units.items())
      if not unit_never_pulls(run_unit) and name not in parsed
    ]
    if missing:
      raise ValueError(
        f"Missing resolved image(s) for {spec.app}: {', '.join(missing)}"
      )
  return parsed


def validate_resolved_for_spec(
  resolved: Mapping[str, str], spec: AppSpec
) -> dict[str, str]:
  return parse_resolved_images(resolved, spec=spec, strict=True, require_complete=True)


def load_resolved_images(raw: object, spec: AppSpec) -> dict[str, str]:
  return parse_resolved_images(raw, spec=spec, strict=False)


def read_resolved_from_logtab(source: Path | str) -> dict[str, object]:
  if isinstance(source, Path):
    if not source.is_file():
      return {}
    text = source.read_text()
  else:
    text = source
  entries = LogTab.parse_lines(text.splitlines())
  return {
    key[len(RESOLVED_IMAGES_PREFIX) :]: json.loads(entry.value)
    for key, entry in entries.items()
    if key.startswith(RESOLVED_IMAGES_PREFIX)
  }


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


def _verify_local_image(ref: str) -> None:
  if image_id(ref) is None:
    raise ValueError(f"Pulled {ref}, but Docker could not verify it locally")


def resolve_and_pull_image(image: str) -> str:
  resolved = explicit_digest_ref(image)
  if resolved is None:
    digest = registry_digest(image)
    if not is_valid_digest(digest):
      raise ValueError(f"Registry returned an invalid digest for {image!r}: {digest!r}")
    resolved = f"{image}@{digest}"
  if image_id(resolved) is None:
    logger.info("Pulling %s", resolved)
    pull_image(resolved)
    _verify_local_image(resolved)
  return resolved


def resolve_images_for_load(
  spec: AppSpec,
  existing_raw: Mapping[str, str] | None = None,
  *,
  refresh: bool = False,
) -> dict[str, str]:
  existing = {} if refresh else load_resolved_images(existing_raw, spec)
  resolved: dict[str, str] = {}
  pulled: dict[str, str] = {}

  for unit_name, unit in spec.run_units.items():
    if unit_never_pulls(unit):
      continue
    if (
      not refresh
      and unit_pull_policy(unit) != "always"
      and (kept := existing.get(unit_name)) is not None
      and image_id(kept) is not None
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
    if image_id(ref) is not None:
      continue
    unit = spec.run_units[unit_name]
    if unit_never_pulls(unit):
      raise ValueError(
        f"Cannot restore {spec.app}: unit {unit_name!r} requires resolved image "
        f"{ref}, which is not present locally and cannot be pulled."
      )
    if ref in fetched:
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
    _verify_local_image(ref)
    fetched.add(ref)
