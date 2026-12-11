"""The controller's state in SQLite: the rules, in order, and the admin's theme.

The rules here are the truth; kelso-fe holds a copy that the controller pushes.
"""

import json
import os
import sqlite3
import time
from pathlib import Path

from yoyo import get_backend, read_migrations

PATH = Path(os.environ.get("FE_DATA", "/data")) / "controller.db"
MIGRATIONS = Path(__file__).parent / "migrations"
PRAGMAS = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
"""


def migrate(path=PATH):
  path.parent.mkdir(parents=True, exist_ok=True)
  backend = get_backend(f"sqlite:///{path}")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(read_migrations(str(MIGRATIONS))))


def _rule(row) -> dict:
  """A row as kelso-fe's rule JSON: no key it does not know, none left empty."""
  rule = {"id": row["id"], "mode": row["mode"], "action": row["action"]}
  if row["note"]:
    rule["note"] = row["note"]
  if row["expires_at"]:
    rule["expires_at"] = row["expires_at"]
  return rule | {"when": json.loads(row["when_"])}


class Store:
  """One SQLite connection, used from the event loop's thread only."""

  def __init__(self, path: Path):
    self._conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    self._conn.row_factory = sqlite3.Row
    self._conn.executescript(PRAGMAS)

  def close(self):
    self._conn.close()

  def rules(self) -> list[dict]:
    rows = self._conn.execute("SELECT * FROM rules ORDER BY position").fetchall()
    return [_rule(row) for row in rows]

  def replace(self, rules: list[dict]) -> None:
    """Makes the stored list this one, in this order. A kept rule keeps its created_at."""
    now = time.time()
    self._conn.execute("BEGIN IMMEDIATE")
    try:
      created = dict(self._conn.execute("SELECT id, created_at FROM rules"))
      self._conn.execute("DELETE FROM rules")
      self._conn.executemany(
        "INSERT INTO rules VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
          (
            r["id"],
            i,
            r.get("note", ""),
            r["mode"],
            r["action"],
            r.get("expires_at"),
            created.get(r["id"], now),
            json.dumps(r["when"]),
          )
          for i, r in enumerate(rules)
        ],
      )
    except BaseException:
      self._conn.execute("ROLLBACK")
      raise
    self._conn.execute("COMMIT")

  def setting(self, name: str, default: str = "") -> str:
    row = self._conn.execute("SELECT value FROM settings WHERE name = ?", (name,))
    found = row.fetchone()
    return found[0] if found else default

  def set_setting(self, name: str, value: str) -> None:
    self._conn.execute(
      "INSERT OR REPLACE INTO settings (name, value) VALUES (?, ?)", (name, value)
    )


if __name__ == "__main__":
  migrate()
