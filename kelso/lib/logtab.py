from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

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

  @staticmethod
  def write_entry(
    path: Path, key: str, operation: Literal["set", "del", "clr"], value: str = ""
  ) -> LogTab.Entry:
    LogTab.validate_key(key)
    LogTab.validate_value(value)
    ts = now_ts()
    line = LogTab.FS.join((ts, operation, key, value))

    data = (line + "\n").encode()
    data_len = len(data)

    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    one_call = True
    try:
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
        path,
      )
    return LogTab.Entry(ts=ts, value=value)

  def __init__(
    self,
    path: Path,
    *,
    title: str = "",
    auto_compact_size_bytes: int = 0,
    auto_compact_history: int = 0,
  ):
    self.path = path
    self._compact_size = auto_compact_size_bytes
    self._compact_history = auto_compact_history
    if not path.is_file():
      header = []
      if title:
        header.append(f"# {title}")
      header.append(f"# {path.name}, created {now_ts()}")
      header.append("# Format: <date>\\t<set|del|clr>\\t<key>\\t<value>\\n")
      header = "\n".join(header)
      fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
      with os.fdopen(fd, "w") as f:
        f.write(header + "\n")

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
    with open(self.path) as f:
      yield from LogTab._iter_records(f, source=str(self.path), at=at)

  @staticmethod
  def parse_lines(lines: Iterable[str]) -> dict[str, LogTab.Entry]:
    return LogTab._replay(LogTab._iter_records(lines, source="<text>"))

  @staticmethod
  def _apply(
    results: dict[str, LogTab.Entry],
    operation: str,
    key: str,
    entry: LogTab.Entry | None = None,
  ) -> None:
    match operation:
      case "set":
        if entry is None:
          raise ValueError("set operation requires an entry")
        results[key] = entry
      case "del":
        results.pop(key, None)
      case "clr":
        for k in [k for k in results if k.startswith(key)]:
          results.pop(k)

  @staticmethod
  def _replay(records: Iterable[list[str]]) -> dict[str, LogTab.Entry]:
    results: dict[str, LogTab.Entry] = {}
    for ts, operation, key, value in records:
      entry = LogTab.Entry(ts=ts, value=value) if operation == "set" else None
      LogTab._apply(results, operation, key, entry)
    return results

  def load(self, at: str | None = None) -> dict[str, Entry]:
    return self._replay(self._records(at))

  def snapshot(self, at: str | None = None) -> LogTabSnapshot:
    return LogTabSnapshot(self.load(at))

  def _maybe_compact(self) -> None:
    if self._compact_size > 0 and self.path.stat().st_size > self._compact_size:
      self.compact(self._compact_history)

  def write(self, key: str, value: str) -> Entry:
    entry = LogTab.write_entry(self.path, key, "set", value)
    self._maybe_compact()
    return entry

  def read(self, key: str) -> Entry | None:
    return self.snapshot().read(key)

  def clear(self, prefix: str, comment: str = "") -> None:
    LogTab.write_entry(self.path, prefix, "clr", comment)
    self._maybe_compact()

  def delete(self, key: str, comment: str = "") -> None:
    LogTab.write_entry(self.path, key, "del", comment)
    self._maybe_compact()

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

  def apply(
    self,
    operation: Literal["set", "del", "clr"],
    key: str,
    entry: LogTab.Entry | None = None,
  ) -> None:
    LogTab._apply(self._entries, operation, key, entry)
