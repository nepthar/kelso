#!/usr/bin/env python3
"""Copy files that apps share into the bundles that use them.

- `files/<path>` belongs at `<path>` in kelso-ui's and kelso-gw's app folders.
- The `bouncer/` module's Go source and go.mod/go.sum, without tests, belong
  in kelso-gw's `fe/bouncer/`, so its frontend builds from its own folder.

Edit the original and run this; a bundle holds copies so it stays a whole folder
on its own.

  shared-ui/sync.py           copy
  shared-ui/sync.py --check   list the copies that differ, and exit 1 if any do

A file deleted from an original is not deleted from the bundles.
Share a file only when it means the same in both apps.
"""

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).parent
ROOT = HERE.parent


def _go_source(path: Path) -> bool:
  return path.name in ("go.mod", "go.sum") or (
    path.suffix == ".go" and not path.name.endswith("_test.go")
  )


SHARES = (
  (
    HERE / "files",
    (ROOT / "apps/net.klso.kelso-ui.klso/ui", ROOT / "apps/net.klso.kelso-gw.klso/gw"),
    lambda path: True,
    False,
  ),
  (
    ROOT / "bouncer",
    (ROOT / "apps/net.klso.kelso-gw.klso/fe/bouncer",),
    _go_source,
    True,
  ),
)


def _copies():
  for originals, bundles, wanted, _ in SHARES:
    for source in sorted(originals.rglob("*")):
      path = source.relative_to(originals)
      stray = any(part.startswith(".") or part == "__pycache__" for part in path.parts)
      if source.is_file() and not stray and wanted(path):
        for bundle in bundles:
          yield source, bundle / path


def extra() -> list[Path]:
  expected = {copy for _, copy in _copies()}
  found = []
  for _, bundles, _, mirror in SHARES:
    if not mirror:
      continue
    for bundle in bundles:
      if not bundle.is_dir():
        continue
      for path in sorted(bundle.rglob("*")):
        if path.is_file() and path not in expected:
          found.append(path)
  return found


def stale() -> list[tuple[Path, Path]]:
  return [
    (source, copy)
    for source, copy in _copies()
    if not copy.is_file() or copy.read_bytes() != source.read_bytes()
  ]


def sync() -> list[Path]:
  pairs = stale()
  for source, copy in pairs:
    copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, copy)
  removed = extra()
  for path in removed:
    path.unlink()
  for _, bundles, _, mirror in SHARES:
    if not mirror:
      continue
    for bundle in bundles:
      if not bundle.is_dir():
        continue
      for folder in sorted(bundle.rglob("*"), reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):
          folder.rmdir()
  return [copy for _, copy in pairs] + removed


if __name__ == "__main__":
  check = sys.argv[1:] == ["--check"]
  if sys.argv[1:] and not check:
    sys.exit(__doc__)
  changed = [copy for _, copy in stale()] + extra() if check else sync()
  for copy in changed:
    print(copy.relative_to(ROOT))
  if check and changed:
    sys.exit("These differ from their originals. Run: shared-ui/sync.py")
