from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from filelock import FileLock

from kelso.lib.util import now_ts

logger = logging.getLogger("kelso.logtab")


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

  FS = "\t"
  KEY_RE = re.compile(r"[a-zA-Z0-9_/.-]+")
  MAX_KEY_LENGTH = 512
  MAX_VAL_LENGTH = 2048

  OPERATIONS = {"set", "del", "clr"}

  @staticmethod
  def validate_key(key: str):
    if len(key) > LogTab.MAX_KEY_LENGTH or LogTab.KEY_RE.fullmatch(key) is None:
      raise ValueError(f"Invalid logtab key: {key}")

  @staticmethod
  def validate_value(val: str):
    if len(val) > LogTab.MAX_VAL_LENGTH or "\n" in val:
      raise ValueError(f"Invalid logtab value or comment: {val}")

  def __init__(
    self,
    path: Path,
    *,
    lock: FileLock | None = None,
    title: str = "",
    auto_compact_size_bytes: int = 0,
    auto_compact_history: int = 0,
  ):
    self.path = path
    self._compact_size = auto_compact_size_bytes
    self._compact_history = auto_compact_history
    self.lock = lock
    self._title = title
    self._snapshot: LogTabSnapshot | None = None

  def invalidate(self) -> None:
    self._snapshot = None

  def _before_write(self) -> None:
    if self.lock is not None and not self.lock.is_locked:
      raise RuntimeError(f"Writing {self.path} requires holding {self.lock.lock_file}")
    self.invalidate()

  def _append(
    self, key: str, operation: Literal["set", "del", "clr"], value: str = ""
  ) -> None:
    LogTab.validate_key(key)
    LogTab.validate_value(value)
    self._before_write()
    ts = now_ts()
    line = LogTab.FS.join((ts, operation, key, value))

    self.path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
      if os.fstat(fd).st_size == 0:
        title = f"# {self._title}\n" if self._title else ""
        line = (
          f"{title}# {self.path.name}, created {ts}\n"
          "# Format: <date>\\t<set|del|clr>\\t<key>\\t<value>\n" + line
        )
      data = (line + "\n").encode()
      data_len = len(data)
      one_call = True
      offset = 0
      while offset < data_len:
        written = os.write(fd, data[offset:])
        if written < data_len - offset:
          one_call = False
        offset += written
    finally:
      os.close(fd)

    if not one_call:
      logger.error(
        "Adding entry %s to %s did not happen atomically - corruption possible",
        line,
        self.path,
      )
    if self._compact_size > 0 and self.path.stat().st_size > self._compact_size:
      self.compact(self._compact_history)

  @staticmethod
  def _iter_records(
    lines: Iterable[str], *, source: str, at: str | None = None
  ) -> Iterator[list[str]]:
    until = datetime.fromisoformat(at) if at is not None else None
    for line_number, line in enumerate(lines, start=1):
      if line.startswith("#") or not line.strip():
        continue
      try:
        split = line.strip("\n").split(LogTab.FS, 3)
        if len(split) != 4 or split[1] not in LogTab.OPERATIONS:
          raise ValueError
        ts_dt: datetime = datetime.fromisoformat(split[0])
      except ValueError:
        logger.error(
          f"Skipping malformed logtab record at {source}:{line_number}: "
          f"{line.rstrip('\n')!r}"
        )
        continue
      if until is not None and ts_dt > until:
        break
      yield split

  def _records(self, at: str | None = None) -> Iterator[list[str]]:
    try:
      f = self.path.open()
    except FileNotFoundError:
      return
    with f:
      yield from LogTab._iter_records(f, source=str(self.path), at=at)

  @staticmethod
  def parse_lines(lines: Iterable[str]) -> dict[str, LogTab.Entry]:
    return LogTab._replay(LogTab._iter_records(lines, source="<text>"))

  @staticmethod
  def _replay(records: Iterable[list[str]]) -> dict[str, LogTab.Entry]:
    results: dict[str, LogTab.Entry] = {}
    for ts, operation, key, value in records:
      match operation:
        case "set":
          results[key] = LogTab.Entry(ts=ts, value=value)
        case "del":
          results.pop(key, None)
        case "clr":
          for k in [k for k in results if k.startswith(key)]:
            results.pop(k)
    return results

  def load(self, at: str | None = None) -> dict[str, Entry]:
    return self.snapshot(at).load()

  def snapshot(self, at: str | None = None) -> LogTabSnapshot:
    if at is not None or self.lock is None:
      return LogTabSnapshot(self._replay(self._records(at)))
    if self._snapshot is None:
      self._snapshot = LogTabSnapshot(self._replay(self._records()))
    return self._snapshot

  def write(self, key: str, value: str) -> None:
    self._append(key, "set", value)

  def read(self, key: str) -> Entry | None:
    return self.snapshot().read(key)

  def clear(self, prefix: str, comment: str = "") -> None:
    self._append(prefix, "clr", comment)

  def delete(self, key: str, comment: str = "") -> None:
    self._append(key, "del", comment)

  def history(self, prefix: str = "", suffix: str = "") -> list[tuple[str, Entry]]:
    if prefix:
      LogTab.validate_key(prefix)
    if suffix:
      LogTab.validate_key(suffix)

    records: list[tuple[str, LogTab.Entry]] = []
    for ts, operation, key, value in self._records():
      if operation != "set":
        continue
      if key.startswith(prefix) and key.endswith(suffix):
        records.append((key, LogTab.Entry(ts=ts, value=value)))
    return records

  def changes(self) -> Iterator[tuple[str, str, Entry]]:
    for ts, operation, key, value in self._records():
      yield operation, key, LogTab.Entry(ts=ts, value=value)

  def compact(self, history: int = 0) -> None:
    if history < 0:
      raise ValueError(f"history must be >= 0, got {history}")

    self._before_write()
    records = list(self._records())
    if len(records) < history:
      return

    current = self._replay(records)
    suffix = records[-history:] if history else []
    suffix_keys = {key for _, _, key, _ in suffix}
    backfill = [
      (entry.ts, "set", key, entry.value)
      for key, entry in current.items()
      if key not in suffix_keys
    ]
    backfill.sort(key=lambda rec: (rec[0], rec[2]))

    compact_path = self.path.with_name(self.path.name + ".compact")
    lines = [
      f"# Compacted logtab at {now_ts()}",
      "# Format: <date>\\t<set|del|clr>\\t<key>\\t<value>\\n",
    ]
    for rec in backfill:
      lines.append(LogTab.FS.join(rec))
    for rec in suffix:
      lines.append(LogTab.FS.join(rec))
    lines.append("# end compacted entries")
    data = ("\n".join(lines) + "\n").encode()

    fd = os.open(compact_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
      offset = 0
      while offset < len(data):
        offset += os.write(fd, data[offset:])
      os.fsync(fd)
    finally:
      os.close(fd)

    os.replace(compact_path, self.path)

  def scan(self, prefix: str = "", suffix: str = "") -> dict[str, Entry]:
    return self.snapshot().scan(prefix, suffix)


class LogTabSnapshot:
  def __init__(self, entries: dict[str, LogTab.Entry]) -> None:
    self._entries = entries

  def load(self) -> dict[str, LogTab.Entry]:
    return dict(self._entries)

  def read(self, key: str) -> LogTab.Entry | None:
    return self._entries.get(key)

  def scan(self, prefix: str = "", suffix: str = "") -> dict[str, LogTab.Entry]:
    if prefix:
      LogTab.validate_key(prefix)
    if suffix:
      LogTab.validate_key(suffix)
    return {
      k: v
      for k, v in self._entries.items()
      if k.startswith(prefix) and k.endswith(suffix)
    }
