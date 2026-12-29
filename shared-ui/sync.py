#!/usr/bin/env python3
"""Copy files that apps share into the bundles that use them.

`files/<path>` belongs at `<path>` in kelso-ui's and kelso-gw's app folders.

Edit the original and run this; a bundle holds copies so it stays a whole folder
on its own.

  shared-ui/sync.py           copy
  shared-ui/sync.py --check   list copies that differ, and
                              exit 1 if any do

A file deleted from `files/` is not deleted from the app folders.
Share a file only when it means the same in both apps.
"""

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).parent
ROOT = HERE.parent


def _copies():
  originals = HERE / "files"
  for source in sorted(originals.rglob("*")):
    path = source.relative_to(originals)
    if not source.is_file() or any(
      part.startswith(".") or part == "__pycache__" for part in path.parts
    ):
      continue
    for bundle in ("net.klso.kelso-ui.klso/ui", "net.klso.kelso-gw.klso/gw"):
      yield source, ROOT / "apps" / bundle / path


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
  return [copy for _, copy in pairs]


if __name__ == "__main__":
  check = sys.argv[1:] == ["--check"]
  if sys.argv[1:] and not check:
    sys.exit(__doc__)
  changed = [copy for _, copy in stale()] if check else sync()
  for copy in changed:
    print(copy.relative_to(ROOT))
  if check and changed:
    sys.exit("These differ from their originals. Run: shared-ui/sync.py")
