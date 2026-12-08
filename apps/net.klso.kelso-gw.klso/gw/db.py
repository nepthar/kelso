"""The gateway's state in SQLite: access, passcodes, visitor and admin sessions.

Every cookie and token is stored as its SHA-256 hash; passcodes as scrypt hashes.
"""

import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from yoyo import get_backend, read_migrations

PATH = Path(os.environ.get("GW_DATA", "/data")) / "gateway.db"
MIGRATIONS = Path(__file__).parent / "migrations"
SESSION_SECONDS = float(os.environ.get("GW_SESSION_DAYS") or 14) * 86400
ADMIN_SECONDS = 12 * 3600
ADMIN_LINK_SECONDS = 600

_conn: sqlite3.Connection | None = None


def migrate(path=PATH):
  path.parent.mkdir(parents=True, exist_ok=True)
  backend = get_backend(f"sqlite:///{path}")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(read_migrations(str(MIGRATIONS))))


def connect(path=PATH):
  global _conn
  _conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
  _conn.row_factory = sqlite3.Row
  _conn.execute("PRAGMA journal_mode = WAL")
  _conn.execute("PRAGMA busy_timeout = 5000")
  _conn.execute("PRAGMA foreign_keys = ON")


def q(sql, *args):
  return _conn.execute(sql, args).fetchall()


def one(sql, *args):
  return _conn.execute(sql, args).fetchone()


@contextmanager
def _tx():
  if _conn.in_transaction:
    yield
    return
  _conn.execute("BEGIN IMMEDIATE")
  try:
    yield
  except BaseException:
    _conn.execute("ROLLBACK")
    raise
  else:
    _conn.execute("COMMIT")


def digest(token):
  return hashlib.sha256(token.encode()).hexdigest()


def _scrypt(value, salt):
  return hashlib.scrypt(value.encode(), salt=salt, n=2**14, r=8, p=1)


def all_access():
  return {row["app"]: row["access"] for row in q("SELECT * FROM access")}


def access(app):
  row = one("SELECT access FROM access WHERE app = ?", app)
  return row["access"] if row else "open"


def set_access(app, value):
  with _tx():
    q("INSERT OR REPLACE INTO access (app, access) VALUES (?, ?)", app, value)
    if value != "gateway":
      end_app_sign_ins(app)


def passcodes():
  return q("SELECT id, app, name, account FROM passcodes ORDER BY app, name")


def passcode(pid):
  return one("SELECT id, app, name, account FROM passcodes WHERE id = ?", pid)


def app_passcodes(app):
  return q("SELECT * FROM passcodes WHERE app = ? ORDER BY id", app)


def match_passcode_rows(rows, value):
  """The passcode row whose value this is, or None. Checks every one."""
  found = None
  for row in rows:
    if hmac.compare_digest(_scrypt(value, row["salt"]), row["hash"]):
      found = found or row
  return found


def match_passcode(app, value):
  """The app's passcode whose value this is, or None. Checks every one."""
  return match_passcode_rows(app_passcodes(app), value)


def add_passcode(app, name, value, account):
  if one("SELECT 1 FROM passcodes WHERE app = ? AND name = ?", app, name):
    raise ValueError(f"{app} already has a passcode named {name}")
  if match_passcode(app, value):
    raise ValueError(f"Another passcode on {app} already has that value")
  salt = secrets.token_bytes(16)
  q(
    "INSERT INTO passcodes (app, name, salt, hash, account, created)"
    " VALUES (?, ?, ?, ?, ?, ?)",
    app,
    name,
    salt,
    _scrypt(value, salt),
    account,
    time.time(),
  )


def change_passcode(pid, value):
  row = passcode(pid)
  if not row:
    raise ValueError("That passcode no longer exists.")
  match = match_passcode(row["app"], value)
  if match and match["id"] != pid:
    raise ValueError(f"Another passcode on {row['app']} already has that value")
  salt = secrets.token_bytes(16)
  hashed = _scrypt(value, salt)
  with _tx():
    end_passcode_sign_ins(pid)
    q(
      "UPDATE passcodes SET salt = ?, hash = ? WHERE id = ?",
      salt,
      hashed,
      pid,
    )


def delete_passcode(pid):
  with _tx():
    end_passcode_sign_ins(pid)
    q("DELETE FROM passcodes WHERE id = ?", pid)


def end_passcode_sign_ins(pid):
  with _tx():
    q(
      "DELETE FROM host_links WHERE (session_id, app) IN"
      " (SELECT session_id, app FROM sign_ins WHERE passcode_id = ?)",
      pid,
    )
    q("DELETE FROM sign_ins WHERE passcode_id = ?", pid)


def end_app_sign_ins(app):
  with _tx():
    q("DELETE FROM host_links WHERE app = ?", app)
    q("DELETE FROM sign_ins WHERE app = ?", app)


def forget_app(app):
  with _tx():
    end_app_sign_ins(app)
    q("DELETE FROM passcodes WHERE app = ?", app)
    q("DELETE FROM access WHERE app = ?", app)


def new_visitor_session(domain, address, user_agent):
  token, now = secrets.token_urlsafe(32), time.time()
  cur = _conn.execute(
    "INSERT INTO visitor_sessions"
    " (cookie_hash, domain, created, last_seen, address, user_agent)"
    " VALUES (?, ?, ?, ?, ?, ?)",
    (digest(token), domain, now, now, address, user_agent),
  )
  return token, cur.lastrowid


def visitor_session(token):
  """The live visitor session for this cookie, or None. Deletes a dead one."""
  if not token:
    return None
  return _live(
    one("SELECT * FROM visitor_sessions WHERE cookie_hash = ?", digest(token))
  )


def visitor_session_by_id(sid):
  return _live(one("SELECT * FROM visitor_sessions WHERE id = ?", sid))


def _live(row):
  if row and row["last_seen"] < time.time() - SESSION_SECONDS:
    end_visitor_session(row["id"])
    return None
  return row


def touch_visitor_session(sid):
  q("UPDATE visitor_sessions SET last_seen = ? WHERE id = ?", time.time(), sid)


def end_visitor_session(sid):
  q("DELETE FROM visitor_sessions WHERE id = ?", sid)


def visitor_sessions():
  rows = q("SELECT * FROM visitor_sessions ORDER BY last_seen DESC")
  return [(row, [s["app"] for s in sign_ins(row["id"])]) for row in rows]


def sign_in(sid, app, pid):
  q(
    "INSERT OR REPLACE INTO sign_ins (session_id, app, passcode_id, created)"
    " VALUES (?, ?, ?, ?)",
    sid,
    app,
    pid,
    time.time(),
  )


def sign_ins(sid):
  return q("SELECT app FROM sign_ins WHERE session_id = ? ORDER BY app", sid)


def sign_in_for(sid, app):
  """The passcode this session signed in to the app with, or None."""
  return one(
    "SELECT p.id, p.name, p.account FROM sign_ins s"
    " JOIN passcodes p ON p.id = s.passcode_id"
    " WHERE s.session_id = ? AND s.app = ?",
    sid,
    app,
  )


def link_host(sid, app, host):
  token = secrets.token_urlsafe(32)
  with _tx():
    q(
      "DELETE FROM host_links WHERE session_id = ? AND app = ? AND host = ?",
      sid,
      app,
      host,
    )
    q(
      "INSERT INTO host_links (cookie_hash, session_id, app, host) VALUES (?, ?, ?, ?)",
      digest(token),
      sid,
      app,
      host,
    )
  return token


def host_link(token):
  if not token:
    return None
  return one("SELECT * FROM host_links WHERE cookie_hash = ?", digest(token))


def new_admin_link():
  token = secrets.token_urlsafe(32)
  q("DELETE FROM admin_links WHERE expires < ?", time.time())
  q(
    "INSERT INTO admin_links VALUES (?, ?)",
    digest(token),
    time.time() + ADMIN_LINK_SECONDS,
  )
  return token


def enter_admin(token):
  """A new admin session's cookie for a live one-time admin link, or None."""
  with _tx():
    cur = _conn.execute(
      "DELETE FROM admin_links WHERE token_hash = ? AND expires > ?",
      (digest(token), time.time()),
    )
    if cur.rowcount != 1:
      return None
    session = secrets.token_urlsafe(32)
    q("INSERT INTO admin_sessions VALUES (?, ?)", digest(session), time.time())
    return session


def admin_session(token):
  """Whether this cookie is a live admin session; slides it if so."""
  if not token:
    return False
  now = time.time()
  q("DELETE FROM admin_sessions WHERE last_seen < ?", now - ADMIN_SECONDS)
  cur = _conn.execute(
    "UPDATE admin_sessions SET last_seen = ? WHERE cookie_hash = ?",
    (now, digest(token)),
  )
  return cur.rowcount == 1


if __name__ == "__main__":
  migrate()
