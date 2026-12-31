"""Compare validated manifests at their TOML paths, with defaults applied."""

import json
import re
from dataclasses import dataclass, field
from difflib import unified_diff
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kelso.lib.bundle import manifest_text
from kelso.lib.manifest import Manifest

if TYPE_CHECKING:
  from kelso.lib.spec import AppSpec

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


def manifest_diff_view(loaded: "AppSpec", incoming: "AppSpec") -> dict[str, Any]:
  if loaded.app != incoming.app:
    raise ValueError(f"Cannot compare {loaded.app} with {incoming.app}")
  diff = compare_manifests(loaded.manifest, incoming.manifest)
  changes = []
  for path in sorted(diff.added.keys() | diff.removed.keys() | diff.changed.keys()):
    row: dict[str, Any] = {"path": list(path)}
    if path in diff.added:
      row["after"] = diff.added[path]
    elif path in diff.removed:
      row["before"] = diff.removed[path]
    else:
      change = diff.changed[path]
      row.update(before=change.before, after=change.after)
    changes.append(row)
  return {"app": loaded.app, "changes": changes}


def source_diff_view(
  loaded: "AppSpec", incoming: "AppSpec", loaded_manifest: Path, source: Path
) -> dict[str, Any]:
  view = manifest_diff_view(loaded, incoming)
  if view["changes"]:
    return view
  lines = unified_diff(
    loaded_manifest.read_text().splitlines(keepends=True),
    manifest_text(source).splitlines(keepends=True),
    fromfile="loaded/manifest.toml",
    tofile="source/manifest.toml",
  )
  diff = "".join(
    line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
    for line in lines
  )
  if diff:
    view["text_diff"] = diff
  return view


def _value(value: object) -> str:
  return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def format_change(row: dict[str, Any]) -> str:
  path = ".".join(
    key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _value(key) for key in row["path"]
  )
  if "before" not in row:
    return f"+ {path} = {_value(row['after'])}"
  if "after" not in row:
    return f"- {path} = {_value(row['before'])}"
  return f"~ {path} = {_value(row['before'])} → {_value(row['after'])}"
