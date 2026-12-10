"""Metric readings and their rollups, in one SQLite file (var/metrics.db).

Owns the tables and what is asked of them. What gets measured is metric.py's;
how long each tier is kept is rollup.py's.
"""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (key TEXT NOT NULL, t INTEGER NOT NULL, v REAL NOT NULL);
CREATE INDEX IF NOT EXISTS readings_key_t ON readings (key, t);
CREATE TABLE IF NOT EXISTS rollups (
  tier TEXT NOT NULL, key TEXT NOT NULL, t INTEGER NOT NULL,
  low REAL NOT NULL, high REAL NOT NULL, mean REAL NOT NULL,
  PRIMARY KEY (tier, key, t)
) WITHOUT ROWID;
"""
# Every key that starts with :prefix.
HAS_PREFIX = "key >= :prefix AND key < :prefix || char(1114111)"


@dataclass(frozen=True, slots=True)
class Reading:
  unix_seconds: int
  value: float


@dataclass(frozen=True, slots=True)
class Rollup:
  t: int
  low: float
  high: float
  mean: float


class MetricDB:
  def __init__(self, path: Path):
    self.path = path

  @contextmanager
  def _open(self) -> Iterator[sqlite3.Connection]:
    # A connection per call: kelsod's threads and the CLI all write here.
    con = sqlite3.connect(self.path, timeout=10)
    try:
      con.execute("PRAGMA journal_mode = WAL")
      con.execute("PRAGMA synchronous = NORMAL")
      con.executescript(SCHEMA)
      with con:
        yield con
    finally:
      con.close()

  def record(self, key: str, value: float, t: int | None = None) -> None:
    t = int(time.time()) if t is None else t
    with self._open() as con:
      con.execute("INSERT INTO readings VALUES (?, ?, ?)", (key, t, float(value)))

  def latest(self, prefix: str, since: int = 0) -> dict[str, Reading]:
    """Each key's newest reading, for keys starting with `prefix` read since `since`."""
    if not self.path.is_file():
      return {}
    # SQLite takes `v` from the row max(t) came from.
    query = (
      f"SELECT key, max(t), v FROM readings WHERE {HAS_PREFIX} AND t >= :since"
      " GROUP BY key"
    )
    with self._open() as con:
      rows = con.execute(query, {"prefix": prefix, "since": since}).fetchall()
    return {key: Reading(t, v) for key, t, v in rows}

  def bucketed(
    self, prefix: str, bucket_s: int, start: int, end: int
  ) -> dict[str, list[Rollup]]:
    """Rollups of the readings taken in [start, end), oldest bucket first."""
    query = (
      "SELECT key, t - t % :b AS bucket, min(v), max(v), avg(v) FROM readings"
      f" WHERE {HAS_PREFIX} AND t >= :start AND t < :end"
      " GROUP BY key, bucket ORDER BY bucket"
    )
    args = {"prefix": prefix, "b": bucket_s, "start": start, "end": end}
    return self._rollups(query, args)

  def stored(self, tier: str, prefix: str, since: int) -> dict[str, list[Rollup]]:
    query = (
      "SELECT key, t, low, high, mean FROM rollups"
      f" WHERE tier = :tier AND {HAS_PREFIX} AND t >= :since ORDER BY t"
    )
    return self._rollups(query, {"tier": tier, "prefix": prefix, "since": since})

  def _rollups(self, query: str, args: dict) -> dict[str, list[Rollup]]:
    if not self.path.is_file():
      return {}
    with self._open() as con:
      rows = con.execute(query, args).fetchall()
    by_key: dict[str, list[Rollup]] = {}
    for key, *rest in rows:
      by_key.setdefault(key, []).append(Rollup(*rest))
    return by_key

  def stored_until(self, tier: str, bucket_s: int) -> int:
    """Where the first bucket this tier has not stored starts."""
    if not self.path.is_file():
      return 0
    with self._open() as con:
      (newest,) = con.execute(
        "SELECT max(t) FROM rollups WHERE tier = ?", (tier,)
      ).fetchone()
    return 0 if newest is None else newest + bucket_s

  def roll_up(self, tier: str, bucket_s: int, end: int, keep_from: int) -> int:
    """Store the tier's finished buckets before `end`; drop its rollups before `keep_from`."""
    start = self.stored_until(tier, bucket_s)
    with self._open() as con:
      written = con.execute(
        "INSERT INTO rollups"
        " SELECT ?, key, t - t % ? AS bucket, min(v), max(v), avg(v) FROM readings"
        " WHERE t >= ? AND t < ? GROUP BY key, bucket",
        (tier, bucket_s, start, end),
      ).rowcount
      con.execute("DELETE FROM rollups WHERE tier = ? AND t < ?", (tier, keep_from))
    return written

  def drop_readings(self, before: int) -> None:
    with self._open() as con:
      con.execute("DELETE FROM readings WHERE t < ?", (before,))
