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


def is_release(ref: str) -> bool:
  return _RELEASE.fullmatch(ref) is not None


def _version(tag: str) -> tuple[int, ...]:
  return tuple(int(part) for part in _RELEASE.fullmatch(tag).groups())


def _release_at(tags: dict[str, str], commit: str | None) -> str | None:
  named = [tag for tag, sha in tags.items() if is_release(tag) and sha == commit]
  return max(named, key=_version) if named else None


def installed_ref() -> str:
  """The ref this kelso sits at: its release tag, when `latest` was asked for."""
  ref = kelso.INSTALLED_REF
  if ref != LATEST:
    return ref
  tags = git.remote_tags(kelso.INSTALLED_FROM)
  return _release_at(tags, kelso.INSTALLED_COMMIT) or ref


@dataclass(frozen=True)
class Update:
  old: str
  new: str
  commit: str


def find_update() -> Update | None:
  """The update on offer; None when this kelso is the newest. Asks the remote."""
  url, ref, commit = kelso.INSTALLED_FROM, kelso.INSTALLED_REF, kelso.INSTALLED_COMMIT
  if ref != LATEST and not is_release(ref):
    newest = git.remote_sha(url, ref)
    if newest is None:
      raise RuntimeError(f"{url} has no tag or branch named {ref}.")
    return None if newest == commit else Update(ref, ref, newest)

  tags = git.remote_tags(url)
  new = _release_at(tags, tags.get(LATEST))
  if new is None:
    raise RuntimeError(
      f"{url} has no `{LATEST}` tag that names a release, so there is no "
      f"newest kelso to move to."
    )
  old = ref if is_release(ref) else _release_at(tags, commit) or ref
  if tags[new] == commit or (is_release(old) and _version(new) <= _version(old)):
    return None
  return Update(old, new, tags[new])
