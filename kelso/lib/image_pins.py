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
  image_exists,
  image_id,
  local_repo_digests,
  pull_image,
  registry_digest,
)
from kelso.lib.logtab import LogTab
from kelso.lib.spec import AppRunUnit, AppSpec

logger = getLogger("kelso.image_pins")

IMAGE_PINS_PREFIX = "meta/images/"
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


def pin_digest(ref: str) -> str:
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


def _matches_declared(pin: str, declared: str) -> bool:
  if "@" in declared:
    return pin == declared
  return pin.partition("@")[0] == declared


def _validate_pin_ref(unit: str, raw: object) -> str:
  if not isinstance(raw, str) or not raw:
    raise ValueError(f"Invalid image pin for unit {unit!r}: expected a string")
  repo, _, digest = split_image_ref(raw)
  if not repo or not is_valid_digest(digest):
    raise ValueError(
      f"Invalid image pin for unit {unit!r}: {raw!r} must include a valid @sha256 digest"
    )
  return raw


def validate_pins_for_spec(pins: Mapping[str, str], spec: AppSpec) -> dict[str, str]:
  validated: dict[str, str] = {}
  for unit, raw in pins.items():
    ref = _validate_pin_ref(unit, raw)
    run_unit = spec.run_units.get(unit)
    if run_unit is None:
      raise ValueError(
        f"Image pin for unit {unit!r} does not match any run unit in {spec.app}"
      )
    if not _matches_declared(ref, run_unit.image):
      raise ValueError(
        f"Image pin for unit {unit!r} ({ref}) does not match "
        f"manifest image {run_unit.image!r}"
      )
    validated[unit] = ref
  return validated


def parse_pins(
  raw: object, *, spec: AppSpec | None = None, strict: bool = True
) -> dict[str, str]:
  if raw is None:
    return {}
  if not isinstance(raw, Mapping):
    if strict:
      raise ValueError("Invalid stored image pins: expected a mapping")
    return {}
  parsed: dict[str, str] = {}
  for unit, entry in raw.items():
    if not isinstance(unit, str) or not unit:
      if strict:
        raise ValueError("Invalid stored image pins: unit name must be a string")
      continue
    try:
      ref = _validate_pin_ref(unit, entry)
    except ValueError:
      if strict:
        raise
      continue
    if spec is not None:
      run_unit = spec.run_units.get(unit)
      if run_unit is None or not _matches_declared(ref, run_unit.image):
        if strict:
          validate_pins_for_spec({unit: ref}, spec)
        continue
    parsed[unit] = ref
  return parsed


def load_valid_pins(raw: object, spec: AppSpec) -> dict[str, str]:
  return parse_pins(raw, spec=spec, strict=False)


def read_pins_from_logtab(source: Path | str) -> dict[str, object]:
  if isinstance(source, Path):
    if not source.is_file():
      return {}
    text = source.read_text()
  else:
    text = source
  entries = LogTab.parse_lines(text.splitlines())
  return {
    key[len(IMAGE_PINS_PREFIX) :]: json.loads(entry.value)
    for key, entry in entries.items()
    if key.startswith(IMAGE_PINS_PREFIX)
  }


def explicit_pin_for(image: str) -> str | None:
  repo, _, digest = split_image_ref(image)
  if digest is None:
    return None
  if not repo or not is_valid_digest(digest):
    raise ValueError(f"Image {image!r} has an invalid digest")
  return image


def with_explicit_pins(pins: Mapping[str, str], spec: AppSpec) -> dict[str, str]:
  complete = dict(pins)
  for unit_name, unit in spec.run_units.items():
    if unit_name not in complete and (pin := explicit_pin_for(unit.image)):
      complete[unit_name] = pin
  return complete


def local_matching_digests(declared: str, target: str | None = None) -> list[str]:
  decl_repo, _, _ = split_image_ref(declared)
  want = canonical_repo(decl_repo)
  found: list[str] = []
  for ref in local_repo_digests(target or declared):
    key = canonical_ref_key(ref)
    if key is not None and key[0] == want and key[1] not in found:
      found.append(key[1])
  return found


def _pin_from_local(declared: str, target: str) -> str | None:
  if explicit := explicit_pin_for(declared):
    return explicit
  digests = local_matching_digests(declared, target)
  if len(digests) != 1:
    return None
  return f"{declared}@{digests[0]}"


def cached_pin_for(image: str) -> str | None:
  return _pin_from_local(image, image)


def container_pin_for(container_id: str, image: str) -> str | None:
  cid_image = container_image_id(container_id)
  return _pin_from_local(image, cid_image) if cid_image else None


def _verify_local_pin(pin: str) -> None:
  if image_id(pin) is None:
    raise ValueError(f"Pulled {pin}, but Docker could not verify it locally")


def resolve_and_pull_pin(image: str, *, force_pull: bool = False) -> str:
  if explicit := explicit_pin_for(image):
    if force_pull or image_id(explicit) is None:
      logger.info("Pulling %s", explicit)
      pull_image(explicit)
      _verify_local_pin(explicit)
    return explicit

  digest = registry_digest(image)
  if not is_valid_digest(digest):
    raise ValueError(f"Registry returned an invalid digest for {image!r}: {digest!r}")
  pin = f"{image}@{digest}"
  logger.info("Pulling %s", pin)
  pull_image(pin)
  _verify_local_pin(pin)
  return pin


def prepare_update_pins(spec: AppSpec) -> dict[str, str]:
  cache: dict[tuple[str, bool], str | None] = {}
  pins: dict[str, str] = {}
  for unit_name, unit in spec.run_units.items():
    never = unit_never_pulls(unit)
    key = (unit.image, never)
    if key not in cache:
      cache[key] = (
        cached_pin_for(unit.image) if never else resolve_and_pull_pin(unit.image)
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
) -> dict[str, str]:
  existing = load_valid_pins(existing_raw, spec)
  running = running_containers or {}
  pins: dict[str, str] = {}
  pulled: dict[str, str] = {}

  def pull_once(image: str) -> str:
    if image not in pulled:
      pulled[image] = resolve_and_pull_pin(image)
    return pulled[image]

  for unit_name, unit in spec.run_units.items():
    if only_units is not None and unit_name not in only_units:
      if unit_name in existing:
        pins[unit_name] = existing[unit_name]
      continue
    if unit_name in existing:
      pins[unit_name] = existing[unit_name]
      continue

    if explicit := explicit_pin_for(unit.image):
      pins[unit_name] = explicit
      continue

    policy = unit_pull_policy(unit)
    if unit_never_pulls(unit):
      if pin := cached_pin_for(unit.image):
        pins[unit_name] = pin
      continue

    if policy == "always":
      if allow_pull:
        pins[unit_name] = pull_once(unit.image)
      continue

    # Existing running container with no stored pin: only trust its verified image.
    if cid := running.get(unit_name):
      if pin := container_pin_for(cid, unit.image):
        pins[unit_name] = pin
      continue

    if pin := cached_pin_for(unit.image):
      pins[unit_name] = pin
      continue
    if not allow_pull or image_exists(unit.image):
      continue
    pins[unit_name] = pull_once(unit.image)
  return pins


def ensure_restored_pins(spec: AppSpec, pins: Mapping[str, str]) -> None:
  fetched: set[str] = set()
  for unit_name, pin in sorted(pins.items()):
    if image_id(pin) is not None:
      continue
    unit = spec.run_units[unit_name]
    if unit_never_pulls(unit):
      raise ValueError(
        f"Cannot restore {spec.app}: unit {unit_name!r} requires pinned image "
        f"{pin}, which is not present locally and cannot be pulled."
      )
    if pin in fetched:
      continue
    try:
      logger.info("Pulling pinned image %s for %s", pin, unit_name)
      pull_image(pin)
    except DockerError as e:
      raise ValueError(
        f"Cannot restore {spec.app}: unit {unit_name!r} needs pinned image "
        f"{pin}, which could not be fetched from the registry. "
        f"Nothing was changed.\n{e}"
      ) from e
    _verify_local_pin(pin)
    fetched.add(pin)
