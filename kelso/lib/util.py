import hashlib
import os
import re
import stat
import string
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator

_IDENTIFIER_RE = re.compile(r"[a-zA-Z0-9_-]+\Z")
_IDENTIFIER_MAX_LEN = 64

# GitHub usernames start and end alphanumeric; `._-` allowed in between.
# Repo names may also start or end with `._-` (`_vibes_` is a real repo).
_GITHUB_USER_RE = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?\Z")
_GITHUB_REPO_RE = re.compile(r"[a-zA-Z0-9._-]+\Z")
_GITHUB_SEGMENT_MAX_LEN = 100


def now_ts() -> str:
  return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def refuse_root(who: str) -> None:
  if os.geteuid() == 0:
    raise RuntimeError(
      f"{who} refuses to run as root: it would leave root-owned files in the "
      f"kelso root. Re-run it without `sudo`, as the user that owns the "
      f"kelso root."
    )


def validate_identifier(value: str) -> str:
  if (
    not value
    or len(value) > _IDENTIFIER_MAX_LEN
    or _IDENTIFIER_RE.fullmatch(value) is None
  ):
    raise ValueError(
      f"Invalid identifier: {value!r}; use up to {_IDENTIFIER_MAX_LEN} letters, "
      f"digits, _ and -"
    )
  return value


def validate_github_segment(value: str, kind: str) -> str:
  pattern = _GITHUB_REPO_RE if kind == "repo" else _GITHUB_USER_RE
  if (
    not value
    or len(value) > _GITHUB_SEGMENT_MAX_LEN
    or (kind == "repo" and value in (".", ".."))
    or pattern.fullmatch(value) is None
  ):
    raise ValueError(f"Invalid GitHub {kind}: {value!r}")
  return value


Identifier = Annotated[str, AfterValidator(validate_identifier)]

ROUTE_KEY_PREFIX = "routes."
KLSO_KEY_PREFIX = "klso."
KLSO_KEYS = frozenset({"domain", "kelso_id", "volumes", "cmd", "routes", "ports"})

# Reserved for kelso's future use: manifests may not mount anything there.
KELSO_GUEST_DIR = "/kelso"

# What a browser hits. `route.scheme` is the backend dial scheme (how a reverse
# proxy talks to the app) and must not leak into `${routes.*}` URLs.
PUBLIC_ROUTE_SCHEME = "https"


class EnvTemplate(string.Template):
  idpattern = r"(?a:[_a-z][_a-z0-9-]*(?:\.[_a-z0-9-]+){0,2})"


def same_path(a: Path, b: Path) -> bool:
  # resolve() keeps case, and macOS filesystems ignore it.
  try:
    return a.samefile(b)
  except OSError:
    return a.resolve() == b.resolve()


def fmt_size(n: float) -> str:
  for unit in ("B", "KB", "MB", "GB", "TB"):
    if n < 1024:
      return f"{n:.1f} {unit}"
    n /= 1024
  return f"{n:.1f} PB"


def path_size(path: Path) -> int:
  if not path.exists():
    return 0
  if path.is_file():
    return path.stat().st_size
  return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _raise(error: OSError) -> None:
  raise error


# Changes whenever what `docker build` would be sent changes: names, bytes and
# modes. Links count as their text, since docker sends them unfollowed.
def folder_digest(source: Path, keep: Callable[[Path], bool] = lambda _: True) -> str:
  entries = []
  for top, dirs, files in os.walk(source, onerror=_raise):
    entries += [Path(top, name) for name in dirs + files]
  digest = hashlib.sha256()
  for path in sorted(entries):
    rel = path.relative_to(source)
    if not keep(rel):
      continue
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
      data = os.readlink(path).encode()
    elif stat.S_ISREG(info.st_mode):
      with path.open("rb") as f:
        data = hashlib.file_digest(f, "sha256").digest()
    else:
      data = b""
    digest.update(f"{rel}\0{info.st_mode:o}\0".encode() + data + b"\0")
  return digest.hexdigest()[:12]
