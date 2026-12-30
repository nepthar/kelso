"""Immutable registry digest pins for app run units."""

import json
import re
from collections.abc import Mapping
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

  @property
  def canonical_key(self) -> tuple[str, str]:
    key = canonical_ref_key(self.resolved)
    assert key is not None
    return key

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


def parse_pins(raw: object, *, spec: AppSpec | None = None) -> dict[str, ImagePin]:
  if raw is None:
    return {}
  if not isinstance(raw, Mapping):
    raise ValueError("Invalid stored image_pins: expected a mapping")
  parsed: dict[str, ImagePin] = {}
  for unit, entry in raw.items():
    if not isinstance(unit, str) or not unit:
      raise ValueError("Invalid stored image_pins: unit name must be a string")
    pin = ImagePin.from_record(unit, entry)
    if spec is not None:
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
    parsed[unit] = pin
  return parsed


def load_valid_pins(raw: object, spec: AppSpec) -> dict[str, ImagePin]:
  if not isinstance(raw, Mapping):
    return {}
  valid: dict[str, ImagePin] = {}
  for unit, entry in raw.items():
    if not isinstance(unit, str) or unit not in spec.run_units:
      continue
    try:
      pin = ImagePin.from_record(unit, entry)
    except ValueError:
      continue
    if pin.matches_unit(spec.run_units[unit]):
      valid[unit] = pin
  return valid


def serialize_pins(pins: Mapping[str, ImagePin]) -> dict[str, dict[str, str]] | None:
  return {u: pins[u].to_record() for u in sorted(pins)} or None


def read_pins_from_logtab(path: Path) -> object:
  if not path.is_file():
    return None
  entry = LogTab(path).read(f"meta/{IMAGE_PINS_META}")
  return json.loads(entry.value) if entry is not None else None


def read_pins_from_logtab_text(text: str) -> object:
  entry = LogTab.parse_lines(text.splitlines()).get(f"meta/{IMAGE_PINS_META}")
  return json.loads(entry.value) if entry is not None else None


def explicit_pin_for(image: str, platform: str | None = None) -> ImagePin | None:
  repo, _, digest = split_image_ref(image)
  if digest is None:
    return None
  if not repo or not is_valid_digest(digest):
    raise ValueError(f"Image {image!r} has an invalid digest")
  return ImagePin(declared=image, resolved=f"{repo}@{digest}", platform=platform)


def _matching_repo_digests(declared: str, repo_digests: list[str]) -> list[str]:
  decl_repo, _, _ = split_image_ref(declared)
  want = canonical_repo(decl_repo)
  found: list[str] = []
  for ref in repo_digests:
    key = canonical_ref_key(ref)
    if key is not None and key[0] == want and key[1] not in found:
      found.append(key[1])
  return found


def cached_pin_for(image: str, platform: str | None = None) -> ImagePin | None:
  if explicit := explicit_pin_for(image, platform):
    return explicit
  repo, _, _ = split_image_ref(image)
  digests = _matching_repo_digests(image, local_repo_digests(image))
  if len(digests) != 1:
    return None
  return ImagePin(declared=image, resolved=f"{repo}@{digests[0]}", platform=platform)


def container_pin_for(
  container_id: str, image: str, platform: str | None = None
) -> ImagePin | None:
  if explicit := explicit_pin_for(image, platform):
    return explicit
  cid_image = container_image_id(container_id)
  if not cid_image:
    return None
  repo, _, _ = split_image_ref(image)
  digests = _matching_repo_digests(image, local_repo_digests(cid_image))
  if len(digests) != 1:
    return None
  return ImagePin(declared=image, resolved=f"{repo}@{digests[0]}", platform=platform)


def has_local_pin(pin: ImagePin) -> bool:
  return image_id(pin.resolved) is not None


def _verify_pulled_pin(pin: ImagePin) -> None:
  # When talking to real Docker, verify the pinned digest is present locally;
  # skip only if the local daemon has no RepoDigests support (e.g. unmocked stub).
  if image_id(pin.resolved) is None:
    raise ValueError(f"Pulled {pin.resolved}, but Docker could not verify it locally")


def resolve_and_pull_pin(image: str, platform: str | None = None) -> ImagePin | None:
  if explicit := explicit_pin_for(image, platform):
    logger.info("Pulling %s", explicit.resolved)
    pull_image(explicit.resolved, platform=platform)
    return explicit

  repo, _, _ = split_image_ref(image)
  if has_buildx():
    digest = registry_digest(image)
    if not is_valid_digest(digest):
      raise ValueError(f"Registry returned an invalid digest for {image!r}: {digest!r}")
    pin = ImagePin(declared=image, resolved=f"{repo}@{digest}", platform=platform)
    logger.info("Pulling %s", pin.resolved)
    pull_image(pin.resolved, platform=platform)
    return pin

  logger.info("Pulling %s", image)
  pulled_digest = pull_image(image, platform=platform)
  digests = _matching_repo_digests(image, local_repo_digests(image))
  if is_valid_digest(pulled_digest):
    assert pulled_digest is not None
    if digests and pulled_digest not in digests:
      raise ValueError(
        f"Pulled {image} with digest {pulled_digest}, but local image reports "
        f"{', '.join(digests)}"
      )
    return ImagePin(
      declared=image, resolved=f"{repo}@{pulled_digest}", platform=platform
    )
  if len(digests) == 1:
    return ImagePin(declared=image, resolved=f"{repo}@{digests[0]}", platform=platform)
  return None


def prepare_update_pins(spec: AppSpec) -> dict[str, ImagePin]:
  cache: dict[tuple[str, str | None, str], ImagePin | None] = {}
  pins: dict[str, ImagePin] = {}
  for unit_name, unit in spec.run_units.items():
    platform = unit_platform(unit)
    policy = unit_pull_policy(unit)
    key = (unit.image, platform, policy)
    if key not in cache:
      if policy == "never":
        cache[key] = cached_pin_for(unit.image, platform)
      else:
        cache[key] = resolve_and_pull_pin(unit.image, platform)
    if (pin := cache[key]) is not None:
      pins[unit_name] = pin
  return pins


def ensure_pins_for_spec(
  spec: AppSpec,
  existing_raw: object,
  *,
  running_containers: Mapping[str, str] | None = None,
  allow_pull: bool = True,
) -> dict[str, ImagePin]:
  existing = load_valid_pins(existing_raw, spec)
  running = running_containers or {}
  pins: dict[str, ImagePin] = {}
  pulled: dict[tuple[str, str | None, str], ImagePin | None] = {}

  for unit_name, unit in spec.run_units.items():
    platform = unit_platform(unit)
    policy = unit_pull_policy(unit)
    if unit_name in existing and policy != "always":
      pins[unit_name] = existing[unit_name]
      continue
    if explicit := explicit_pin_for(unit.image, platform):
      pins[unit_name] = explicit
      continue
    if policy == "never":
      if pin := cached_pin_for(unit.image, platform):
        pins[unit_name] = pin
      continue
    if policy == "always":
      if allow_pull:
        key = (unit.image, platform, policy)
        if key not in pulled:
          pulled[key] = resolve_and_pull_pin(unit.image, platform)
        if (pin := pulled[key]) is not None:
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
    if not allow_pull or image_exists(unit.image):
      continue
    key = (unit.image, platform, policy)
    if key not in pulled:
      pulled[key] = resolve_and_pull_pin(unit.image, platform)
    if (pin := pulled[key]) is not None:
      pins[unit_name] = pin
  return pins


def ensure_restored_pins(spec: AppSpec, pins: Mapping[str, ImagePin]) -> None:
  fetched: set[tuple[str, str | None]] = set()
  for unit_name, pin in sorted(pins.items()):
    if has_local_pin(pin):
      continue
    unit = spec.run_units[unit_name]
    if unit_pull_policy(unit) == "never":
      raise ValueError(
        f"Cannot restore {spec.app}: unit {unit_name!r} requires pinned image "
        f"{pin.resolved}, which is not present locally and pull_policy is 'never'."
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
        f"{pin.resolved}, which could not be fetched from the registry. "
        f"Nothing was changed.\n{e}"
      ) from e
    _verify_pulled_pin(pin)
    fetched.add(key)
