import sqlite3

import db
from yoyo import get_backend, read_migrations


def test_migrations_carry_an_old_gateway_forward(tmp_path):
  path = tmp_path / "old.db"
  backend = get_backend(f"sqlite:///{path}")
  migrations = read_migrations(str(db.MIGRATIONS))
  old = migrations.filter(lambda m: m.id in ("0001.initial", "0002.settings"))
  with backend.lock():
    backend.apply_migrations(backend.to_apply(old))
  conn = sqlite3.connect(path)
  conn.executescript("""
    INSERT INTO access VALUES ('a', 'open'), ('b', 'own'), ('c', 'gateway');
    INSERT INTO routes VALUES ('m', 'net.klso.m', 'example.com', 'h', 1, 'http');
    INSERT INTO routes VALUES ('nas', 'route:nas', 'example.com', 'h', 2, 'http');
    INSERT INTO admin_links VALUES ('x', 0);
  """)
  conn.commit()

  db.migrate(path)
  access = dict(conn.execute("SELECT app, access FROM access"))
  assert access == {"a": "pass", "b": "pass", "c": "passcode"}
  made_by = dict(conn.execute("SELECT subdomain, made_by FROM routes"))
  assert made_by == {"m": "kelso", "nas": "admin"}
  tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
  assert "admin_links" not in tables and "tokens" in tables


def test_a_tokens_apps_are_renamed_to_carry_its_name(tmp_path):
  path = tmp_path / "old.db"
  backend = get_backend(f"sqlite:///{path}")
  migrations = read_migrations(str(db.MIGRATIONS))
  old = migrations.filter(lambda m: m.id < "0007")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(old))
  conn = sqlite3.connect(path)
  conn.executescript("""
    INSERT INTO routes VALUES ('m', 'net.klso.m', 'example.com', 'h', 1, 'http', 'kelso');
    INSERT INTO routes VALUES ('ha', 'net.klso.ha', 'example.com', 'h', 2, 'http', 'ha');
    INSERT INTO access VALUES ('net.klso.m', 'passcode'), ('net.klso.ha', 'passcode');
    INSERT INTO passcodes VALUES (1, 'net.klso.ha', 'p', x'00', x'00', NULL, 0);
  """)
  conn.commit()

  db.migrate(path)
  assert dict(conn.execute("SELECT subdomain, app FROM routes")) == {
    "m": "net.klso.m",
    "ha": "net.klso.ha@ha",
  }
  assert {r[0] for r in conn.execute("SELECT app FROM access")} == {
    "net.klso.m",
    "net.klso.ha@ha",
  }
  assert conn.execute("SELECT app FROM passcodes").fetchone()[0] == "net.klso.ha@ha"
