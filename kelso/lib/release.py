"""Which kelso to install next, read from its repository's tags.

A release is a `vX.Y.Z` tag, and `latest` is a tag moved to the newest one as
it is cut. A kelso installed from a release, or from `latest`, moves to the
release `latest` names. One installed from a branch follows that branch.
"""

import re
from dataclasses import dataclass

import kelso
from kelso.lib import git

LATEST = "latest"
_RELEASE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


def _version(tag: str) -> tuple[int, ...] | None:
  found = _RELEASE.fullmatch(tag)
  return tuple(int(part) for part in found.groups()) if found else None


@dataclass(frozen=True)
class Update:
  ref: str
  commit: str


def find_update() -> Update | None:
  """The update on offer; None when this kelso is the newest. Asks the remote."""
  url, ref, commit = kelso.INSTALLED_FROM, kelso.INSTALLED_REF, kelso.INSTALLED_COMMIT
  if ref != LATEST and _version(ref) is None:
    newest = git.remote_sha(url, ref)
    if newest is None:
      raise RuntimeError(
        f"Kelso follows a release or a branch, and {url} has no branch named "
        f"{ref}. A commit id is not followed. Install what you want by name:\n"
        f'  uv tool install --force "git+{url}@latest"\n'
        f"  kelso system update --post"
      )
    return None if newest == commit else Update(ref, newest)

  tags = git.remote_tags(url)
  named = [t for t, sha in tags.items() if _version(t) and sha == tags.get(LATEST)]
  if not named:
    raise RuntimeError(
      f"{url} has no `{LATEST}` tag that names a release, so there is no "
      f"newest kelso to move to."
    )
  new = max(named, key=_version)
  if tags[new] == commit or _version(f"v{kelso.RELEASE}") >= _version(new):
    return None
  return Update(new, tags[new])
