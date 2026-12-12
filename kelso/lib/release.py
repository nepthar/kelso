"""Which kelso to install next. A kelso follows the branch it was installed
from: `latest` moves once per release, `main` on every commit. A release tag
(`vX.Y`, or `vX.Y.Z` for a point release) pins it.
"""

import re
from dataclasses import dataclass

import kelso
from kelso.lib import git

_RELEASE_TAG = re.compile(r"v\d+\.\d+(\.\d+)?")


@dataclass(frozen=True)
class Update:
  ref: str
  commit: str


def pinned() -> bool:
  return bool(kelso.INSTALLED_REF and _RELEASE_TAG.fullmatch(kelso.INSTALLED_REF))


def find_update() -> Update | None:
  url, ref, commit = kelso.INSTALLED_FROM, kelso.INSTALLED_REF, kelso.INSTALLED_COMMIT
  assert url is not None and ref is not None
  newest = git.remote_sha(url, ref)
  if newest is None:
    raise RuntimeError(
      f"{url} has no branch named {ref}, and kelso does not follow a commit id. "
      f"Install the branch to follow:\n"
      f'  uv tool install --force "git+{url}@latest"\n'
      f"  kelso system update --post"
    )
  return None if newest == commit else Update(ref, newest)
