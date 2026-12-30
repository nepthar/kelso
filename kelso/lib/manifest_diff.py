"""Compare validated manifests at their TOML paths, with defaults applied."""

from dataclasses import dataclass, field

from kelso.lib.manifest import Manifest

type KeyPath = tuple[str, ...]


@dataclass(frozen=True)
class Change:
  before: object
  after: object


@dataclass(frozen=True)
class ManifestDiff:
  added: dict[KeyPath, object] = field(default_factory=dict)
  removed: dict[KeyPath, object] = field(default_factory=dict)
  changed: dict[KeyPath, Change] = field(default_factory=dict)

  def __bool__(self) -> bool:
    return bool(self.added or self.removed or self.changed)


def _same(a: object, b: object) -> bool:
  # TOML distinguishes true from 1, even inside a list of Compose tables.
  if type(a) is not type(b):
    return False
  if isinstance(a, list) and isinstance(b, list):
    return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
  if isinstance(a, dict) and isinstance(b, dict):
    return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
  return a == b


def compare_manifests(first: Manifest, second: Manifest) -> ManifestDiff:
  added: dict[KeyPath, object] = {}
  removed: dict[KeyPath, object] = {}
  changed: dict[KeyPath, Change] = {}

  def walk(path: KeyPath, before: dict, after: dict) -> None:
    for key in sorted(before.keys() | after.keys()):
      here = (*path, key)
      if key not in before:
        added[here] = after[key]
      elif key not in after:
        removed[here] = before[key]
      elif isinstance(before[key], dict) and isinstance(after[key], dict):
        walk(here, before[key], after[key])
      elif not _same(before[key], after[key]):
        changed[here] = Change(before[key], after[key])

  walk((), first.model_dump(exclude_none=True), second.model_dump(exclude_none=True))
  return ManifestDiff(added, removed, changed)
