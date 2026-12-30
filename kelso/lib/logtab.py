import logging
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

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
      return int(datetime.fromisoformat(self.ts).timestamp())

  FS = "\t"
  KEY_RE = re.compile(r"[a-zA-Z0-9_/.-]+\Z")
  MAX_KEY_LENGTH = 512
  MAX_VAL_LENGTH = 2048

  OPERATIONS = set(["set", "del", "clr"])

  @staticmethod
  def validate_key(key: str):
    if (
      not key
      or len(key) > LogTab.MAX_KEY_LENGTH
      or LogTab.KEY_RE.fullmatch(key) is None
    ):
      raise ValueError(f"Invalid logtab key: {key}")

  @staticmethod
  def validate_value(val: str):
    if len(val) > LogTab.MAX_VAL_LENGTH or "\n" in val:
      raise ValueError(f"Invalid logtab value or comment: {val}")

  @staticmethod
  def validate_operation(operation: str):
    if operation not in ("set", "del", "clr"):
      raise ValueError(f"Invalid logtab operation: {operation}")

  @staticmethod
  def write_entry(path: Path, key: str, operation: str, value: str = "") -> None:
    LogTab.validate_key(key)
    LogTab.validate_operation(operation)
    LogTab.validate_value(value)
    line = LogTab.FS.join((now_ts(), operation, key, value))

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
      header = []
      if title:
        header.append(f"# {title}")
      header.append(f"# {path.name}, created {now_ts()}")
      header.append("# Format: <date>\\t<set|del|clr>\\t<key>\\t<value>\\n")
      header = "\n".join(header)
      fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
      with os.fdopen(fd, "w") as f:
        f.write(header + "\n")

  def _value_err(self, errmsg: str) -> None:
    if self.strict:
      raise ValueError(errmsg)
    else:
      logger.error(errmsg)

  def _records(self) -> Iterator[list[str]]:
    with open(self.path) as f:
      for line_number, line in enumerate(f, start=1):
        if line.startswith("#") or not line.strip():
          continue
        try:
          split = line.strip("\n").split(LogTab.FS, 3)
          if len(split) != 4 or split[1] not in LogTab.OPERATIONS:
            raise ValueError
          datetime.fromisoformat(split[0])
        except ValueError:
          errmsg = (
            f"Skipping malformed logtab record at {self.path}:{line_number}: "
            f"{line.rstrip('\n')!r}"
          )
          self._value_err(errmsg)
          continue
        yield split

  @staticmethod
  def parse_lines(
    lines: Iterable[str],
    *,
    at: str | None = None,
    source: str = "<text>",
    on_error=None,
  ) -> dict[str, "LogTab.Entry"]:
    until = datetime.fromisoformat(at) if at is not None else None
    results: dict[str, LogTab.Entry] = {}
    for line_number, line in enumerate(lines, start=1):
      if line.startswith("#") or not line.strip():
        continue
      try:
        split = line.strip("\n").split(LogTab.FS, 3)
        if len(split) != 4 or split[1] not in LogTab.OPERATIONS:
          raise ValueError
        ts_dt = datetime.fromisoformat(split[0])
      except ValueError:
        errmsg = (
          f"Skipping malformed logtab record at {source}:{line_number}: "
          f"{line.rstrip('\n')!r}"
        )
        if on_error is not None:
          on_error(errmsg)
        else:
          logger.error(errmsg)
        continue
      ts, operation, key, value = split
      if until is not None and ts_dt > until:
        break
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
    with open(self.path) as f:
      return LogTab.parse_lines(
        f, at=at, source=str(self.path), on_error=self._value_err
      )

  def _maybe_compact(self) -> None:
    if self._compact_size > 0 and self.path.stat().st_size > self._compact_size:
      self.compact(self._compact_history)

  def write(self, key: str, value: str):
    LogTab.write_entry(self.path, key, "set", value)
    self._maybe_compact()

  def read(self, key: str) -> Entry | None:
    return self.load().get(key)

  def clear(self, prefix: str, comment: str = "") -> None:
    LogTab.write_entry(self.path, prefix, "clr", comment)
    self._maybe_compact()

  def delete(self, key: str, comment: str = "") -> None:
    if self.strict and key not in self.load():
      raise ValueError(f"Key {key} not found in logtab {self.path} for deletion")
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
    current: dict[str, LogTab.Entry] = {}
    for ts, operation, key, value in records:
      match operation:
        case "set":
          current[key] = LogTab.Entry(ts=ts, value=value)
        case "del":
          current.pop(key, None)
        case "clr":
          to_delete = [k for k in current if k.startswith(key)]
          for k in to_delete:
            current.pop(k)

    if history > 0 and len(records) < history:
      return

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
    compact_path.unlink(missing_ok=True)

  def scan(self, prefix: str = "", suffix: str = "") -> dict[str, Entry]:
    if prefix:
      LogTab.validate_key(prefix)
    if suffix:
      LogTab.validate_key(suffix)

    data = self.load()
    return {
      k: v for k, v in data.items() if k.startswith(prefix) and k.endswith(suffix)
    }
