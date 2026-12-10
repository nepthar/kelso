"""Metric readings and their rollups, in one SQLite file (var/metrics.db).

Owns the tables and what is asked of them. What gets measured is metric.py's;
how long each tier is kept is rollup.py's.
"""

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

# A reading is ~21 bytes: its series by number, and no index but the primary
# key, which keeps one series' readings together in time order for a graph.
# The daily rollup and trim scan the whole table instead.
SCHEMA = """
CREATE TABLE IF NOT EXISTS series (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS readings (
  series INTEGER NOT NULL, t INTEGER NOT NULL, v REAL NOT NULL,
  PRIMARY KEY (series, t)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS rollups (
  tier TEXT NOT NULL, series INTEGER NOT NULL, t INTEGER NOT NULL,
  low REAL NOT NULL, high REAL NOT NULL, mean REAL NOT NULL,
  PRIMARY KEY (tier, series, t)
) WITHOUT ROWID;
"""
# Every series whose key starts with :prefix.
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
    self._local = threading.local()

  @property
  def _con(self) -> sqlite3.Connection:
    """This thread's connection: kelsod's threads and the CLI all write here."""
    con = getattr(self._local, "con", None)
    if con is None:
      # Autocommit: every statement here is a whole change.
      con = sqlite3.connect(self.path, timeout=10, isolation_level=None)
      # WAL lets a graph be read while a reading is written. With it, NORMAL
      # syncs at a checkpoint and not at every write: a power cut can lose the
      # last readings, never the file.
      con.execute("PRAGMA journal_mode = WAL")
      con.execute("PRAGMA synchronous = NORMAL")
      con.execute("PRAGMA temp_store = MEMORY")
      con.executescript(SCHEMA)
      self._local.con = con
    return con

  def _series(self, key: str) -> int:
    found = self._con.execute("SELECT id FROM series WHERE key = ?", (key,)).fetchone()
    if found:
      return found[0]
    self._con.execute("INSERT OR IGNORE INTO series (key) VALUES (?)", (key,))
    return self._series(key)

  def record(self, key: str, value: float, t: int | None = None) -> None:
    t = int(time.time()) if t is None else t
    self._con.execute(
      "INSERT OR REPLACE INTO readings VALUES (?, ?, ?)",
      (self._series(key), t, float(value)),
    )

  def latest(self, prefix: str, since: int = 0) -> dict[str, Reading]:
    """Each key's newest reading, for keys starting with `prefix` read since `since`."""
    if not self.path.is_file():
      return {}
    query = (
      "SELECT key, t, v FROM series JOIN readings ON series = id"
      f" WHERE {HAS_PREFIX} AND t >= :since"
      " AND t = (SELECT max(t) FROM readings WHERE series = id)"
    )
    rows = self._con.execute(query, {"prefix": prefix, "since": since})
    return {key: Reading(t, v) for key, t, v in rows}

  def bucketed(
    self, prefix: str, bucket_s: int, start: int, end: int
  ) -> dict[str, list[Rollup]]:
    """Rollups of the readings taken in [start, end), oldest bucket first."""
    query = (
      "SELECT key, t - t % :b AS bucket, min(v), max(v), avg(v)"
      " FROM series JOIN readings ON series = id"
      f" WHERE {HAS_PREFIX} AND t >= :start AND t < :end"
      " GROUP BY id, bucket ORDER BY bucket"
    )
    args = {"prefix": prefix, "b": bucket_s, "start": start, "end": end}
    return self._rollups(query, args)

  def stored(self, tier: str, prefix: str, since: int) -> dict[str, list[Rollup]]:
    query = (
      "SELECT key, t, low, high, mean FROM series JOIN rollups ON series = id"
      f" WHERE tier = :tier AND {HAS_PREFIX} AND t >= :since ORDER BY t"
    )
    return self._rollups(query, {"tier": tier, "prefix": prefix, "since": since})

  def _rollups(self, query: str, args: dict) -> dict[str, list[Rollup]]:
    if not self.path.is_file():
      return {}
    by_key: dict[str, list[Rollup]] = {}
    for key, *rest in self._con.execute(query, args):
      by_key.setdefault(key, []).append(Rollup(*rest))
    return by_key

  def stored_until(self, tier: str, bucket_s: int) -> int:
    """Where the first bucket this tier has not stored starts."""
    if not self.path.is_file():
      return 0
    (newest,) = self._con.execute(
      "SELECT max(t) FROM rollups WHERE tier = ?", (tier,)
    ).fetchone()
    return 0 if newest is None else newest + bucket_s

  def roll_up(self, tier: str, bucket_s: int, end: int, keep_from: int) -> int:
    """Store the tier's finished buckets before `end`; drop its rollups before `keep_from`."""
    start = self.stored_until(tier, bucket_s)
    written = self._con.execute(
      "INSERT INTO rollups"
      " SELECT ?, series, t - t % ? AS bucket, min(v), max(v), avg(v) FROM readings"
      " WHERE t >= ? AND t < ? GROUP BY series, bucket",
      (tier, bucket_s, start, end),
    ).rowcount
    self._con.execute("DELETE FROM rollups WHERE tier = ? AND t < ?", (tier, keep_from))
    return written

  def drop_readings(self, before: int) -> None:
    """Drop readings from before `before`, and the series that then have nothing."""
    self._con.execute("DELETE FROM readings WHERE t < ?", (before,))
    self._con.execute(
      "DELETE FROM series"
      " WHERE NOT EXISTS (SELECT 1 FROM readings WHERE series = id)"
      " AND id NOT IN (SELECT series FROM rollups)"
    )
    self._con.execute("PRAGMA optimize")
