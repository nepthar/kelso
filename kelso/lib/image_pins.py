"""Immutable registry digest pins for app run units."""

import json
import re
from collections.abc import Mapping, Set
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path

from kelso.lib.docker import (
  DockerError,
  container_image_id,
  has_buildx,
  image_exists,
  image_id,
  local_repo_digests,
  pull_image,
  registry_digest,
)
from kelso.lib.logtab import LogTab
from kelso.lib.spec import AppRunUnit, AppSpec

logger = getLogger("kelso.image_pins")

IMAGE_PINS_META = "image_pins"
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


def unit_platform(unit: AppRunUnit) -> str | None:
  raw = unit.compose_extra.get("platform")
  return str(raw) if raw else None


def unit_pull_policy(unit: AppRunUnit) -> str:
  raw = unit.compose_extra.get("pull_policy")
  return str(raw).lower() if raw else ""


def unit_never_pulls(unit: AppRunUnit) -> bool:
  return unit_pull_policy(unit) in ("never", "build") or "build" in unit.compose_extra


@dataclass(frozen=True)
class ImagePin:
  declared: str
  resolved: str
  platform: str | None = None

  @property
  def digest(self) -> str:
    _, _, digest = split_image_ref(self.resolved)
    assert digest is not None
    return digest

  def matches_unit(self, unit: AppRunUnit) -> bool:
    return self.declared == unit.image and self.platform == unit_platform(unit)

  def to_record(self) -> dict[str, str]:
    record = {"declared": self.declared, "resolved": self.resolved}
    if self.platform:
      record["platform"] = self.platform
    return record

  @classmethod
  def from_record(cls, unit: str, raw: object) -> "ImagePin":
    if not isinstance(raw, Mapping):
      raise ValueError(f"Invalid image pin for unit {unit!r}: expected a mapping")
    declared = raw.get("declared")
    resolved = raw.get("resolved")
    platform = raw.get("platform")
    if not isinstance(declared, str) or not declared:
      raise ValueError(f"Invalid image pin for unit {unit!r}: missing declared image")
    if not isinstance(resolved, str) or not resolved:
      raise ValueError(f"Invalid image pin for unit {unit!r}: missing resolved image")
    if platform is not None and (not isinstance(platform, str) or not platform):
      raise ValueError(f"Invalid image pin for unit {unit!r}: invalid platform")
    decl_repo, _, decl_digest = split_image_ref(declared)
    res_repo, res_tag, res_digest = split_image_ref(resolved)
    if not decl_repo or not res_repo or res_tag is not None:
      raise ValueError(
        f"Invalid image pin for unit {unit!r}: {resolved!r} must be repo@sha256:..."
      )
    if not is_valid_digest(res_digest):
      raise ValueError(
        f"Invalid image pin for unit {unit!r}: {resolved!r} has an invalid digest"
      )
    if canonical_repo(res_repo) != canonical_repo(decl_repo):
      raise ValueError(
        f"Invalid image pin for unit {unit!r}: {resolved!r} does not match "
        f"repository of {declared!r}"
      )
    if decl_digest is not None and res_digest != decl_digest:
      raise ValueError(
        f"Invalid image pin for unit {unit!r}: digest {res_digest} does not match "
        f"declared {declared!r}"
      )
    return cls(declared=declared, resolved=resolved, platform=platform)


@dataclass(frozen=True)
class ImageChange:
  unit: str
  declared: str
  before: str | None
  after: str | None

  def format(self) -> str:
    old = _short_digest(self.before) if self.before else "(unpinned)"
    new = _short_digest(self.after) if self.after else "(unpinned)"
    return f"~ {self.unit} ({self.declared}): {old} → {new}"


def _short_digest(ref_or_digest: str) -> str:
  _, _, digest = split_image_ref(ref_or_digest)
  val = digest or ref_or_digest
  if val.startswith("sha256:") and len(val) > 19:
    return val[:19] + "…"
  return val


def diff_image_pins(
  before: Mapping[str, ImagePin], after: Mapping[str, ImagePin]
) -> tuple[ImageChange, ...]:
  changes: list[ImageChange] = []
  for unit in sorted(before.keys() | after.keys()):
    old, new = before.get(unit), after.get(unit)
    old_ref = old.resolved if old else None
    new_ref = new.resolved if new else None
    if old_ref == new_ref:
      continue
    declared = new.declared if new else old.declared  # type: ignore[union-attr]
    changes.append(
      ImageChange(unit=unit, declared=declared, before=old_ref, after=new_ref)
    )
  return tuple(changes)


def validate_pins_for_spec(
  pins: Mapping[str, ImagePin], spec: AppSpec
) -> dict[str, ImagePin]:
  validated: dict[str, ImagePin] = {}
  for unit, pin in pins.items():
    run_unit = spec.run_units.get(unit)
    if run_unit is None:
      raise ValueError(
        f"Image pin for unit {unit!r} does not match any run unit in {spec.app}"
      )
    if not pin.matches_unit(run_unit):
      raise ValueError(
        f"Image pin for unit {unit!r} ({pin.declared}) does not match "
        f"manifest image {run_unit.image!r}"
      )
    validated[unit] = pin
  return validated


def parse_pins(
  raw: object, *, spec: AppSpec | None = None, strict: bool = True
) -> dict[str, ImagePin]:
  if raw is None:
    return {}
  if not isinstance(raw, Mapping):
    if strict:
      raise ValueError("Invalid stored image_pins: expected a mapping")
    return {}
  parsed: dict[str, ImagePin] = {}
  for unit, entry in raw.items():
    if not isinstance(unit, str) or not unit:
      if strict:
        raise ValueError("Invalid stored image_pins: unit name must be a string")
      continue
    try:
      pin = ImagePin.from_record(unit, entry)
    except ValueError:
      if strict:
        raise
      continue
    if spec is not None:
      run_unit = spec.run_units.get(unit)
      if run_unit is None or not pin.matches_unit(run_unit):
        if strict:
          validate_pins_for_spec({unit: pin}, spec)
        continue
    parsed[unit] = pin
  return parsed


def load_valid_pins(raw: object, spec: AppSpec) -> dict[str, ImagePin]:
  return parse_pins(raw, spec=spec, strict=False)


def serialize_pins(pins: Mapping[str, ImagePin]) -> dict[str, dict[str, str]] | None:
  return {u: pins[u].to_record() for u in sorted(pins)} or None


def read_pins_from_logtab(source: Path | str) -> object:
  if isinstance(source, Path):
    if not source.is_file():
      return None
    text = source.read_text()
  else:
    text = source
  entry = LogTab.parse_lines(text.splitlines()).get(f"meta/{IMAGE_PINS_META}")
  return json.loads(entry.value) if entry is not None else None


def explicit_pin_for(image: str, platform: str | None = None) -> ImagePin | None:
  repo, _, digest = split_image_ref(image)
  if digest is None:
    return None
  if not repo or not is_valid_digest(digest):
    raise ValueError(f"Image {image!r} has an invalid digest")
  return ImagePin(declared=image, resolved=f"{repo}@{digest}", platform=platform)


def with_explicit_pins(
  pins: Mapping[str, ImagePin], spec: AppSpec
) -> dict[str, ImagePin]:
  complete = dict(pins)
  for unit_name, unit in spec.run_units.items():
    if unit_name not in complete and (
      pin := explicit_pin_for(unit.image, unit_platform(unit))
    ):
      complete[unit_name] = pin
  return complete


def local_matching_digests(
  declared: str, target: str | None = None, *, platform: str | None = None
) -> list[str]:
  decl_repo, _, _ = split_image_ref(declared)
  want = canonical_repo(decl_repo)
  found: list[str] = []
  for ref in local_repo_digests(target or declared, platform=platform):
    key = canonical_ref_key(ref)
    if key is not None and key[0] == want and key[1] not in found:
      found.append(key[1])
  return found


def _pin_from_local(
  declared: str, target: str, platform: str | None
) -> ImagePin | None:
  if explicit := explicit_pin_for(declared, platform):
    return explicit
  repo, _, _ = split_image_ref(declared)
  digests = local_matching_digests(declared, target, platform=platform)
  if len(digests) != 1:
    return None
  return ImagePin(declared=declared, resolved=f"{repo}@{digests[0]}", platform=platform)


def cached_pin_for(image: str, platform: str | None = None) -> ImagePin | None:
  return _pin_from_local(image, image, platform)


def container_pin_for(
  container_id: str, image: str, platform: str | None = None
) -> ImagePin | None:
  cid_image = container_image_id(container_id)
  return _pin_from_local(image, cid_image, platform) if cid_image else None


def _verify_local_pin(pin: ImagePin) -> None:
  if image_id(pin.resolved, platform=pin.platform) is None:
    plat = f" for platform {pin.platform}" if pin.platform else ""
    raise ValueError(
      f"Pulled {pin.resolved}{plat}, but Docker could not verify it locally"
    )


def resolve_and_pull_pin(
  image: str, platform: str | None = None, *, force_pull: bool = False
) -> ImagePin | None:
  if explicit := explicit_pin_for(image, platform):
    if force_pull or image_id(explicit.resolved, platform=platform) is None:
      logger.info("Pulling %s", explicit.resolved)
      pull_image(explicit.resolved, platform=platform)
      _verify_local_pin(explicit)
    return explicit

  repo, _, _ = split_image_ref(image)
  if has_buildx():
    digest = registry_digest(image)
    if not is_valid_digest(digest):
      raise ValueError(f"Registry returned an invalid digest for {image!r}: {digest!r}")
    pin = ImagePin(declared=image, resolved=f"{repo}@{digest}", platform=platform)
    logger.info("Pulling %s", pin.resolved)
    pull_image(pin.resolved, platform=platform)
    _verify_local_pin(pin)
    return pin

  logger.info("Pulling %s", image)
  pulled_digest = pull_image(image, platform=platform)
  digests = local_matching_digests(image, platform=platform)
  if is_valid_digest(pulled_digest):
    assert pulled_digest is not None
    pin = ImagePin(
      declared=image, resolved=f"{repo}@{pulled_digest}", platform=platform
    )
    if pulled_digest not in digests:
      raise ValueError(
        f"Pulled {image} with digest {pulled_digest}, but local image reports "
        f"{', '.join(digests) or '(none)'}"
      )
    _verify_local_pin(pin)
    return pin
  if len(digests) == 1:
    return ImagePin(declared=image, resolved=f"{repo}@{digests[0]}", platform=platform)
  return None


def prepare_update_pins(spec: AppSpec) -> dict[str, ImagePin]:
  cache: dict[tuple[str, str | None, bool], ImagePin | None] = {}
  pins: dict[str, ImagePin] = {}
  for unit_name, unit in spec.run_units.items():
    platform = unit_platform(unit)
    never = unit_never_pulls(unit)
    key = (unit.image, platform, never)
    if key not in cache:
      cache[key] = (
        cached_pin_for(unit.image, platform)
        if never
        else resolve_and_pull_pin(unit.image, platform)
      )
    if (pin := cache[key]) is not None:
      pins[unit_name] = pin
  return pins


def ensure_pins_for_spec(
  spec: AppSpec,
  existing_raw: object,
  *,
  running_containers: Mapping[str, str] | None = None,
  allow_pull: bool = True,
  only_units: Set[str] | None = None,
) -> dict[str, ImagePin]:
  existing = load_valid_pins(existing_raw, spec)
  running = running_containers or {}
  pins: dict[str, ImagePin] = {}
  pulled: dict[tuple[str, str | None], ImagePin | None] = {}

  def pull_once(image: str, platform: str | None) -> ImagePin | None:
    key = (image, platform)
    if key not in pulled:
      pulled[key] = resolve_and_pull_pin(image, platform)
    return pulled[key]

  for unit_name, unit in spec.run_units.items():
    if only_units is not None and unit_name not in only_units:
      if unit_name in existing:
        pins[unit_name] = existing[unit_name]
      continue
    if unit_name in existing:
      pins[unit_name] = existing[unit_name]
      continue

    platform = unit_platform(unit)
    if explicit := explicit_pin_for(unit.image, platform):
      pins[unit_name] = explicit
      continue

    policy = unit_pull_policy(unit)
    if unit_never_pulls(unit):
      if pin := cached_pin_for(unit.image, platform):
        pins[unit_name] = pin
      continue

    if policy == "always":
      if allow_pull and (pin := pull_once(unit.image, platform)):
        pins[unit_name] = pin
      continue

    # Existing running container with no stored pin: only trust its verified image.
    if cid := running.get(unit_name):
      if pin := container_pin_for(cid, unit.image, platform):
        pins[unit_name] = pin
      continue

    if pin := cached_pin_for(unit.image, platform):
      pins[unit_name] = pin
      continue
    if not allow_pull or image_exists(unit.image, platform=platform):
      continue
    if pin := pull_once(unit.image, platform):
      pins[unit_name] = pin
  return pins


def ensure_restored_pins(spec: AppSpec, pins: Mapping[str, ImagePin]) -> None:
  fetched: set[tuple[str, str | None]] = set()
  for unit_name, pin in sorted(pins.items()):
    if image_id(pin.resolved, platform=pin.platform) is not None:
      continue
    plat = f" ({pin.platform})" if pin.platform else ""
    unit = spec.run_units[unit_name]
    if unit_never_pulls(unit):
      raise ValueError(
        f"Cannot restore {spec.app}: unit {unit_name!r} requires pinned image "
        f"{pin.resolved}{plat}, which is not present locally and cannot be pulled."
      )
    key = (pin.resolved, pin.platform)
    if key in fetched:
      continue
    try:
      logger.info("Pulling pinned image %s for %s", pin.resolved, unit_name)
      pull_image(pin.resolved, platform=pin.platform)
    except DockerError as e:
      raise ValueError(
        f"Cannot restore {spec.app}: unit {unit_name!r} needs pinned image "
        f"{pin.resolved}{plat}, which could not be fetched from the registry. "
        f"Nothing was changed.\n{e}"
      ) from e
    _verify_local_pin(pin)
    fetched.add(key)
