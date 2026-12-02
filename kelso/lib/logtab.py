"""An append-only key-value log: one tab-separated `set`, `del` or `clr` per line."""

import logging
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from kelso.lib.util import now_ts

logger = logging.getLogger("kelso.logtab")

FORMAT = "# Format: <date>\\t<set|del|clr>\\t<key>\\t<value>\\n"


def _write(path: Path, text: str, flags: int) -> bool:
  """Write text to path; False when it took more than one write call."""
  data = text.encode()
  fd = os.open(path, os.O_WRONLY | os.O_CREAT | flags, 0o600)
  try:
    calls = 0
    while data:
      data = data[os.write(fd, data) :]
      calls += 1
    if flags & os.O_TRUNC:
      os.fsync(fd)
  finally:
    os.close(fd)
  return calls <= 1


class LogTab:
  @dataclass(frozen=True, slots=True)
  class Entry:
    ts: str
    value: str

    @property
    def datetime(self) -> datetime:
      return datetime.fromisoformat(self.ts)

    @property
    def unix_seconds(self) -> int:
      return int(self.datetime.timestamp())

  KEY_RE = re.compile(r"[a-zA-Z0-9_/.-]+\Z")
  MAX_KEY_LENGTH = 512
  MAX_VAL_LENGTH = 2048

  def __init__(
    self,
    path: Path,
    *,
    strict: bool = False,
    title: str = "",
    auto_compact_size_bytes: int = 0,
    auto_compact_history: int = 0,
  ):
    self.strict = strict
    self.path = path
    self._compact_size = auto_compact_size_bytes
    self._compact_history = auto_compact_history
    if not path.is_file():
      header = [f"# {title}"] if title else []
      header += [f"# {path.name}, created {now_ts()}", FORMAT]
      _write(path, "\n".join(header) + "\n", os.O_TRUNC)

  @staticmethod
  def _check_key(key: str, *, optional: bool = False) -> None:
    if optional and not key:
      return
    if not key or len(key) > LogTab.MAX_KEY_LENGTH or not LogTab.KEY_RE.fullmatch(key):
      raise ValueError(f"Invalid logtab key: {key}")

  def _append(self, op: str, key: str, value: str = "") -> None:
    self._check_key(key)
    if len(value) > self.MAX_VAL_LENGTH or "\n" in value:
      raise ValueError(f"Invalid logtab value or comment: {value}")
    line = "\t".join((now_ts(), op, key, value))
    if not _write(self.path, line + "\n", os.O_APPEND):
      logger.error(
        "Adding entry %s to %s did not happen atomically - corruption possible",
        line,
        self.path,
      )
    if 0 < self._compact_size < self.path.stat().st_size:
      self.compact(self._compact_history)

  def _records(self) -> Iterator[list[str]]:
    with open(self.path) as f:
      for number, line in enumerate(f, start=1):
        if line.startswith("#") or not line.strip():
          continue
        record = line.strip("\n").split("\t", 3)
        try:
          if len(record) != 4 or record[1] not in ("set", "del", "clr"):
            raise ValueError
          datetime.fromisoformat(record[0])
        except ValueError:
          message = (
            f"Skipping malformed logtab record at {self.path}:{number}: "
            f"{line.rstrip('\n')!r}"
          )
          if self.strict:
            raise ValueError(message) from None
          logger.error(message)
          continue
        yield record

  def load(self, at: str | None = None) -> dict[str, Entry]:
    until = datetime.fromisoformat(at) if at is not None else None
    state: dict[str, LogTab.Entry] = {}
    for ts, op, key, value in self._records():
      if until is not None and datetime.fromisoformat(ts) > until:
        break
      if op == "set":
        state[key] = LogTab.Entry(ts, value)
      elif op == "del":
        state.pop(key, None)
      else:
        for cleared in [k for k in state if k.startswith(key)]:
          del state[cleared]
    return state

  def write(self, key: str, value: str) -> None:
    self._append("set", key, value)

  def read(self, key: str) -> Entry | None:
    return self.load().get(key)

  def clear(self, prefix: str, comment: str = "") -> None:
    self._append("clr", prefix, comment)

  def delete(self, key: str, comment: str = "") -> None:
    if self.strict and key not in self.load():
      raise ValueError(f"Key {key} not found in logtab {self.path} for deletion")
    self._append("del", key, comment)

  def history(self, prefix: str = "", suffix: str = "") -> list[tuple[str, Entry]]:
    """Every `set` whose key matches, oldest first."""
    self._check_key(prefix, optional=True)
    self._check_key(suffix, optional=True)
    return [
      (key, LogTab.Entry(ts, value))
      for ts, op, key, value in self._records()
      if op == "set" and key.startswith(prefix) and key.endswith(suffix)
    ]

  def scan(self, prefix: str = "", suffix: str = "") -> dict[str, Entry]:
    self._check_key(prefix, optional=True)
    self._check_key(suffix, optional=True)
    return {
      k: v
      for k, v in self.load().items()
      if k.startswith(prefix) and k.endswith(suffix)
    }

  def compact(self, history: int = 0) -> None:
    """Rewrite as the current values, then the last `history` records as they were."""
    if history < 0:
      raise ValueError(f"history must be >= 0, got {history}")
    records = list(self._records())
    if history > 0 and len(records) < history:
      return
    tail = records[-history:] if history else []
    in_tail = {key for _, _, key, _ in tail}
    current = sorted(
      (entry.ts, "set", key, entry.value)
      for key, entry in self.load().items()
      if key not in in_tail
    )
    lines = [f"# Compacted logtab at {now_ts()}", FORMAT]
    lines += ["\t".join(record) for record in [*current, *tail]]
    lines.append("# end compacted entries")
    scratch = self.path.with_name(self.path.name + ".compact")
    _write(scratch, "\n".join(lines) + "\n", os.O_TRUNC)
    os.replace(scratch, self.path)
