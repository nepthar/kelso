#!/usr/bin/env python3
"""Copy the files kelso-ui, kelso-gw and kelso-fe share from `files/` into each bundle.

A file at `files/<path>` belongs at `<path>` in each bundle's app folder. Edit it
here and run this; a bundle holds copies so it stays a whole folder on its own.

  shared-ui/sync.py           copy
  shared-ui/sync.py --check   list the copies that differ, and exit 1 if any do

A file deleted from `files/` is not deleted from the bundles.
Share a file only when it means the same in both apps.
"""

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).parent
FILES = HERE / "files"
BUNDLES = (
  HERE.parent / "apps/net.klso.kelso-ui.klso/ui",
  HERE.parent / "apps/net.klso.kelso-gw.klso/gw",
  HERE.parent / "apps/net.klso.kelso-fe.klso/ctl",
)


def _stray(source: Path) -> bool:
  """What macOS or Python left behind, such as .DS_Store."""
  parts = source.relative_to(FILES).parts
  return any(part.startswith(".") or part == "__pycache__" for part in parts)


def stale() -> list[Path]:
  """The copies that are missing or differ from `files/`."""
  return [
    copy
    for source in sorted(FILES.rglob("*"))
    if source.is_file() and not _stray(source)
    for copy in (bundle / source.relative_to(FILES) for bundle in BUNDLES)
    if not copy.is_file() or copy.read_bytes() != source.read_bytes()
  ]


def sync() -> list[Path]:
  """Rewrite the stale copies, and say which they were."""
  copies = stale()
  for copy in copies:
    for bundle in BUNDLES:
      if copy.is_relative_to(bundle):
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(FILES / copy.relative_to(bundle), copy)
  return copies


if __name__ == "__main__":
  check = sys.argv[1:] == ["--check"]
  if sys.argv[1:] and not check:
    sys.exit(__doc__)
  changed = stale() if check else sync()
  for path in changed:
    print(path.relative_to(HERE.parent))
  if check and changed:
    sys.exit("These differ from shared-ui/files. Run: shared-ui/sync.py")
