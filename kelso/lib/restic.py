import json
import os
import socket
import subprocess
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from logging import getLogger
from pathlib import Path
from typing import Any

from kelso.lib.docker import DOCKER
from kelso.lib.util import fmt_size

logger = getLogger("kelso.restic")

# Pinned by digest: a backup format is not something to take updates to blind.
# The digest is the multi-architecture index, so it serves amd64 and arm64.
RESTIC_IMAGE = (
  "restic/restic:0.19.1"
  "@sha256:136600b6ff6843d61d355f7f71f460a166429f35de6fd11b568fece3c9a4d510"
)

# Docker Desktop's file sharing on macOS (VirtioFS) fails every read() of a
# file once O_NOATIME is added to it with fcntl(F_SETFL), and restic does that
# to each file it backs up. This profile makes only that call fail, with EPERM
# (fcntl, F_SETFL = 4, O_NOATIME = 0o1000000), which restic ignores, so it
# reads without O_NOATIME. A profile replaces Docker's default filter rather
# than adding to it, so it is used only where the bug is.
SKIP_NOATIME = sys.platform == "darwin"
NOATIME_SECCOMP = Path(__file__).with_name("restic-seccomp.json")

REPO = "/repo"
CACHE = "/cache"
TARGET = "/restore"

# Backup and restore run as root to read/preserve root-owned volume files.
# Afterwards, hand any newly created root-owned files in the repository or
# cache back to the user kelso runs as. A chown that fails (a root-squashing
# share, say) does not fail the command it follows.
OWNED_BY_KELSO = (
  'restic "$@"; status=$?; '
  f'find {REPO} {CACHE} -user 0 -exec chown "$KELSO_UID:$KELSO_GID" {{}} + 2>/dev/null; '
  "exit $status"
)


# Restic's exit status when the password opens no key in the repository.
WRONG_PASSWORD = 12
# Restic's exit status when another lock on the repository is in the way.
LOCKED = 11


def _first_error(stderr: str) -> str:
  errors = []
  for line in stderr.splitlines():
    try:
      message = json.loads(line)
    except ValueError:
      message = line.strip()
    if isinstance(message, dict):
      if message.get("message_type") == "exit_error":
        continue
      message = (message.get("error") or {}).get("message") or message.get("message")
    if message:
      errors.append(str(message))
  more = f" (and {len(errors) - 1} more errors)" if len(errors) > 1 else ""
  return errors[0][:300] + more if errors else ""


class ResticError(RuntimeError):
  def __init__(self, message: str, returncode: int | None = None) -> None:
    super().__init__(message)
    self.returncode = returncode


@dataclass(frozen=True)
class Snapshot:
  id: str
  # When it was taken, as kelso writes timestamps: UTC, to the second.
  time: str
  tags: dict[str, str]
  paths: tuple[str, ...]
  # What it backed up, in bytes, before dedup and compression.
  size: int = 0


def _timestamp(raw: str) -> str:
  # Restic writes nanoseconds, which fromisoformat does not read.
  head, _, rest = raw.partition(".")
  digits = rest[: len(rest) - len(rest.lstrip("0123456789"))]
  offset = (rest[len(digits) :] if rest else "") or "Z"
  stamp = f"{head}.{digits[:6].ljust(6, '0')}{offset}" if rest else head
  moment = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(UTC)
  return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Restic:
  def __init__(
    self, repo: Path, password: str, cache: Path, owner: tuple[int, int] | None = None
  ) -> None:
    self.repo, self._password, self._cache = repo, password, cache
    self.owner = owner or (os.getuid(), os.getgid())

  def run(
    self,
    args: list[str],
    binds: Mapping[Path, str] | None = None,
    *,
    what: str,
    writable: bool = False,
    say: bool = False,
    as_root: bool = False,
  ) -> str:
    if say:
      logger.info("restic: %s", what)
    self._cache.mkdir(parents=True, exist_ok=True)
    mode = "rw" if writable else "ro"
    mounts = [(self.repo.resolve(), REPO, "rw"), (self._cache.resolve(), CACHE, "rw")]
    mounts += [(host.resolve(), guest, mode) for host, guest in (binds or {}).items()]
    for host, _, _ in mounts:
      if ":" in str(host):
        raise ValueError(f"Kelso cannot use a path containing a colon: {host}")
    uid, gid = self.owner
    env = ["RESTIC_PASSWORD", f"RESTIC_REPOSITORY={REPO}", f"RESTIC_CACHE_DIR={CACHE}"]
    if as_root:
      env += [f"KELSO_UID={uid}", f"KELSO_GID={gid}"]
      tail = ["--entrypoint", "sh", RESTIC_IMAGE, "-c", OWNED_BY_KELSO, "restic", *args]
    else:
      tail = ["-u", f"{uid}:{gid}", RESTIC_IMAGE, *args]
    cmd = [DOCKER, "run", "--rm"]
    if SKIP_NOATIME:
      cmd += ["--security-opt", f"seccomp={NOATIME_SECCOMP}"]
    cmd += [arg for value in env for arg in ("-e", value)]
    cmd += [
      arg for host, guest, mode in mounts for arg in ("-v", f"{host}:{guest}:{mode}")
    ]
    cmd += tail
    logger.debug("restic: %s", " ".join(args))
    environ = {**os.environ, "RESTIC_PASSWORD": self._password}
    result = subprocess.run(cmd, env=environ, capture_output=True, text=True)
    if result.returncode == LOCKED and args[:1] != ["unlock"]:
      # A restic killed mid-run (a reboot, the OOM killer) leaves its lock
      # behind, and its container is gone, so nothing will ever release it.
      # Plain `unlock` removes only stale locks: ones not refreshed for half
      # an hour, which a live restic does every five minutes. Then try once
      # more; a lock that is still held fails the same way again.
      self.run(["unlock"], what="clear stale backup repository locks")
      result = subprocess.run(cmd, env=environ, capture_output=True, text=True)
    if result.returncode != 0:
      detail = _first_error(result.stderr)
      raise ResticError(
        f"Unable to {what}: restic exited {result.returncode}"
        + (f": {detail}" if detail else ""),
        result.returncode,
      )
    return result.stdout

  def exists(self) -> bool:
    return (self.repo / "config").is_file()

  def init(self) -> bool:
    if self.exists():
      return False
    self.repo.mkdir(parents=True, exist_ok=True)
    self.run(["init"], what=f"create a backup repository at {self.repo}", say=True)
    return True

  def _backup(self, sources: Mapping[Path, str], args: list[str], **kw: Any) -> dict:
    args = ["backup", "--json", "--host", socket.gethostname(), *args]
    out = self.run([*args, *sources.values()], sources, as_root=True, **kw)
    for line in out.splitlines():
      message = json.loads(line)
      if message.get("message_type") == "summary":
        return message
    raise ResticError(f"Unable to {kw['what']}: restic reported no summary")

  def backup(
    self, sources: Mapping[Path, str], tags: Mapping[str, str], *, what: str
  ) -> str:
    args = [arg for key, value in tags.items() for arg in ("--tag", f"{key}={value}")]
    done = self._backup(sources, args, what=what, say=True)
    files = sum(
      int(done.get(key, 0))
      for key in ("files_new", "files_changed", "files_unmodified")
    )
    added = fmt_size(float(done.get("data_added", 0)))
    total = fmt_size(float(done.get("total_bytes_processed", 0)))
    seconds = float(done.get("total_duration", 0))
    noun = "file" if files == 1 else "files"
    logger.info(f"restic: {files} {noun}, {added} new of {total}, {seconds:.1f}s")
    return str(done["snapshot_id"])

  def added_by(self, sources: Mapping[Path, str]) -> int:
    done = self._backup(sources, ["--dry-run"], what="measure a backup")
    return int(done.get("data_added", 0))

  def check(self) -> None:
    self.run(["check"], what="check the backup repository", say=True)

  def snapshots(self, tags: Mapping[str, str] | None = None) -> list[Snapshot]:
    args = ["snapshots", "--json"]
    if tags:
      args += ["--tag", ",".join(f"{k}={v}" for k, v in tags.items())]
    found = [
      Snapshot(
        id=raw["id"],
        time=_timestamp(raw["time"]),
        tags=dict(tag.partition("=")[::2] for tag in raw.get("tags") or ()),
        paths=tuple(raw.get("paths") or ()),
        size=int((raw.get("summary") or {}).get("total_bytes_processed", 0)),
      )
      for raw in json.loads(self.run(args, what="list backups") or "[]")
    ]
    return sorted(found, key=lambda s: s.time)

  def restore(self, snapshot_id: str, target: Path, *, what: str) -> None:
    target.mkdir(parents=True, exist_ok=True)
    args = ["restore", snapshot_id, "--target", TARGET]
    self.run(args, {target: TARGET}, what=what, writable=True, say=True, as_root=True)

  def dump(self, snapshot_id: str, path: str, *, what: str) -> str:
    return self.run(["dump", snapshot_id, path], what=what)

  def forget(self, snapshot_ids: Iterable[str], *, what: str) -> None:
    ids = list(snapshot_ids)
    if ids:
      self.run(["forget", *ids], what=what, say=True)

  def prune(self) -> None:
    self.run(["prune"], what="free the space of forgotten backups", say=True)

  def change_password(self, new_password: str, scratch: Path) -> None:
    scratch.mkdir(parents=True, exist_ok=True)
    secret = scratch / "new-password"
    try:
      with os.fdopen(os.open(secret, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
        f.truncate()
        f.write(new_password)
      args = ["key", "passwd", "--new-password-file", f"{TARGET}/new-password"]
      what = "change the backup repository's password"
      self.run(args, {scratch: TARGET}, what=what, say=True)
    finally:
      secret.unlink(missing_ok=True)
    self._password = new_password
