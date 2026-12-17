"""Every cookie and token is stored as its SHA-256 hash; passcodes and domain
accounts' passwords as scrypt hashes.
"""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from yoyo import get_backend, read_migrations

PATH = Path(os.environ.get("GW_DATA", "/data")) / "gateway.db"
MIGRATIONS = Path(__file__).parent / "migrations"
DEFAULTS = {
  "session_days": 14,
  "lockdown_failures": 100,
  "lockdown_minutes": 5,
  "welcome": "",
}
ADMIN_SECONDS = 12 * 3600
KEEP = 30 * 86400

# Negative cache_size is KiB (16 MB); mmap_size is bytes (64 MB). Both must fit
# under the manifest's mem_limit.
PRAGMAS = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;
PRAGMA cache_size = -16000;
PRAGMA mmap_size = 67108864;
PRAGMA temp_store = MEMORY;
"""

SESSIONS = (
  "SELECT v.*, d.username FROM visitor_sessions v"
  " LEFT JOIN domain_accounts d ON d.id = v.domain_account_id"
)

UNLINKED = (
  "SELECT * FROM app_sessions a WHERE (a.visitor_session_id IS NULL OR NOT EXISTS"
  " (SELECT 1 FROM host_links h WHERE h.visitor_session_id = a.visitor_session_id"
  " AND h.app = a.app AND h.host = a.host))"
)

RESERVED_TOKEN_NAMES = {"kelso", "admin"}
THIS_HOST = "this host"


class Access(NamedTuple):
  auth: bool = True
  paused: bool = False
  internet: bool = False
  internet_open: bool = False


class AuthResult(NamedTuple):
  app_account: str | None


def migrate(path=PATH):
  path.parent.mkdir(parents=True, exist_ok=True)
  backend = get_backend(f"sqlite:///{path}")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(read_migrations(str(MIGRATIONS))))


def digest(token):
  return hashlib.sha256(token.encode()).hexdigest()


def _scrypt(value, salt):
  return hashlib.scrypt(value.encode(), salt=salt, n=2**14, r=8, p=1)


# Runs on another thread: never touch the connection there, a transaction owns it.
async def _hash(value):
  salt = secrets.token_bytes(16)
  return salt, await asyncio.to_thread(_scrypt, value, salt)


def match_passcode_rows(rows, value):
  found = None
  for row in rows:
    if hmac.compare_digest(_scrypt(value, row["salt"]), row["hash"]):
      found = found or row
  return found


class Store:
  def __init__(self, path: Path):
    self.path = path
    self._on_sign_ins_ended = None
    self._conn: sqlite3.Connection | None = None
    # RouteCache compares this; bump it on any route or app change.
    self.routes_version = 0
    self.settings: dict = dict(DEFAULTS)
    self._access: dict[str, Access] = {}
    self._written: dict[int, float] = {}
    self.connect()

  def set_on_sign_ins_ended(self, callback) -> None:
    self._on_sign_ins_ended = callback

  def _notify_ended(self) -> None:
    if self._on_sign_ins_ended is not None:
      self._on_sign_ins_ended()

  def connect(self):
    if self._conn is not None:
      self._conn.close()
    self.routes_version += 1
    # Used by one thread at a time: the event loop, or a test's thread.
    self._conn = sqlite3.connect(
      self.path, isolation_level=None, check_same_thread=False
    )
    self._conn.row_factory = sqlite3.Row
    self._conn.executescript(PRAGMAS)
    self.settings = dict(DEFAULTS)
    self.settings.update(
      {row["name"]: row["value"] for row in self.q("SELECT * FROM settings")}
    )
    self._access = {
      row["app"]: Access(
        bool(row["auth"]),
        bool(row["paused"]),
        bool(row["internet"]),
        bool(row["internet_open"]),
      )
      for row in self.q("SELECT * FROM access")
    }
    self._written.clear()

  def close(self):
    if self._conn is not None:
      self._conn.close()
      self._conn = None

  def q(self, sql, *args):
    return self._conn.execute(sql, args).fetchall()

  def one(self, sql, *args):
    return self._conn.execute(sql, args).fetchone()

  @contextmanager
  def _tx(self):
    if self._conn.in_transaction:
      yield
      return
    self._conn.execute("BEGIN IMMEDIATE")
    try:
      yield
    except BaseException:
      self._conn.execute("ROLLBACK")
      raise
    else:
      self._conn.execute("COMMIT")

  def set_setting(self, name, value):
    self.q("INSERT OR REPLACE INTO settings (name, value) VALUES (?, ?)", name, value)
    self.settings[name] = value

  def new_relay_key(self):
    self.set_setting("relay_key", secrets.token_hex(32))

  def routes(self):
    return self.q("SELECT * FROM routes ORDER BY subdomain")

  def route(self, subdomain):
    return self.one("SELECT * FROM routes WHERE subdomain = ?", subdomain)

  def app_routes(self, app):
    return self.q("SELECT * FROM routes WHERE app = ? ORDER BY subdomain", app)

  def put_route(
    self, subdomain, app, domain, address, port, scheme, sign_in, made_by, name="main"
  ):
    self.routes_version += 1
    self.q(
      "INSERT OR REPLACE INTO routes"
      " (subdomain, app, domain, address, port, scheme, made_by, name, sign_in)"
      " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
      subdomain,
      app,
      domain,
      address,
      port,
      scheme,
      made_by,
      name,
      json.dumps(sign_in or {}),
    )

  def delete_route(self, subdomain):
    self.routes_version += 1
    removed = None
    with self._tx():
      row = self.route(subdomain)
      if not row:
        return None
      app = row["app"]
      self.q("DELETE FROM routes WHERE subdomain = ?", subdomain)
      self.q(
        "DELETE FROM host_links WHERE app = ? AND host = ?",
        app,
        f"{subdomain}.{row['domain']}",
      )
      if not self.one("SELECT 1 FROM routes WHERE app = ?", app):
        self.end_app_sign_ins(app)
        removed = app
    self._notify_ended()
    return removed

  def all_access(self):
    return dict(self._access)

  def access(self, app) -> Access:
    return self._access.get(app, Access())

  def _set_access(self, app, access: Access):
    self.q(
      "INSERT OR REPLACE INTO access (app, auth, paused, internet, internet_open)"
      " VALUES (?, ?, ?, ?, ?)",
      app,
      *map(int, access),
    )
    self._access[app] = access

  def set_auth(self, app, on: bool):
    with self._tx():
      access = self.access(app)._replace(auth=on)
      self._set_access(app, access if on else access._replace(internet_open=False))
      if not on:
        self.end_app_sign_ins(app)

  def set_paused(self, app, paused: bool):
    with self._tx():
      self._set_access(app, self.access(app)._replace(paused=paused))

  def set_internet(self, app, internet: bool, internet_open: bool):
    with self._tx():
      access = self.access(app)._replace(internet=internet, internet_open=internet_open)
      self._set_access(app, access)

  def passcodes(self):
    return self.q("SELECT id, app, name, app_account FROM passcodes ORDER BY app, name")

  def passcode(self, pid):
    return self.one(
      "SELECT id, app, name, app_account FROM passcodes WHERE id = ?", pid
    )

  def app_passcodes(self, app):
    return self.q("SELECT * FROM passcodes WHERE app = ? ORDER BY id", app)

  async def match_passcode(self, app, value):
    rows = self.app_passcodes(app)
    found = await asyncio.to_thread(match_passcode_rows, rows, value)
    # It can be changed or deleted while its hash is worked out.
    return found and self.one(
      "SELECT * FROM passcodes WHERE id = ? AND hash = ?", found["id"], found["hash"]
    )

  async def add_passcode(self, app, name, value, app_account):
    if await self.match_passcode(app, value):
      raise ValueError(f"Another passcode on {app} already has that value")
    salt, hashed = await _hash(value)
    if self.one("SELECT 1 FROM passcodes WHERE app = ? AND name = ?", app, name):
      raise ValueError(f"{app} already has a passcode named {name}")
    self.q(
      "INSERT INTO passcodes (app, name, salt, hash, app_account, created)"
      " VALUES (?, ?, ?, ?, ?, ?)",
      app,
      name,
      salt,
      hashed,
      app_account,
      time.time(),
    )

  async def change_passcode(self, pid, value):
    row = self.passcode(pid)
    if not row:
      raise ValueError("That passcode no longer exists.")
    match = await self.match_passcode(row["app"], value)
    if match and match["id"] != pid:
      raise ValueError(f"Another passcode on {row['app']} already has that value")
    salt, hashed = await _hash(value)
    with self._tx():
      self.end_passcode_sign_ins(pid)
      self.q(
        "UPDATE passcodes SET salt = ?, hash = ? WHERE id = ?",
        salt,
        hashed,
        pid,
      )

  def delete_passcode(self, pid):
    with self._tx():
      self.end_passcode_sign_ins(pid)
      self.q("DELETE FROM passcodes WHERE id = ?", pid)

  def end_passcode_sign_ins(self, pid):
    with self._tx():
      for row in self.q(
        "SELECT visitor_session_id, app FROM sign_ins WHERE passcode_id = ?", pid
      ):
        self._end_app_links(row["app"], "SELECT ?", row["visitor_session_id"])
      self.q("DELETE FROM sign_ins WHERE passcode_id = ?", pid)

  def end_app_sign_ins(self, app):
    with self._tx():
      self._end_app_links(app, "SELECT id FROM visitor_sessions")
      self.q("DELETE FROM sign_ins WHERE app = ?", app)

  def forget_app(self, app):
    with self._tx():
      self.end_app_sign_ins(app)
      self.q("DELETE FROM passcodes WHERE app = ?", app)
      self.q("DELETE FROM grants WHERE app = ?", app)
      self.q("DELETE FROM access WHERE app = ?", app)
      self.q("DELETE FROM app_sessions WHERE app = ?", app)
      self._access.pop(app, None)

  def domain_accounts(self):
    return self.q(
      "SELECT d.id, d.username, d.name, d.email, d.active, d.created,"
      " (SELECT count(*) FROM grants g WHERE g.domain_account_id = d.id) AS grants,"
      " (SELECT count(*) FROM visitor_sessions v"
      "  WHERE v.domain_account_id = d.id AND v.last_seen >= ?) AS browsers"
      " FROM domain_accounts d ORDER BY d.username",
      self._oldest_live(),
    )

  def domain_account(self, aid):
    return self.one(
      "SELECT id, username, name, email, active, created FROM domain_accounts"
      " WHERE id = ?",
      aid,
    )

  async def add_domain_account(self, username, name, password):
    salt, hashed = await _hash(password)
    if self.one("SELECT 1 FROM domain_accounts WHERE username = ?", username):
      raise ValueError(f"There is already a domain account named {username}.")
    cur = self._conn.execute(
      "INSERT INTO domain_accounts (username, name, salt, hash, created)"
      " VALUES (?, ?, ?, ?, ?)",
      (username, name, salt, hashed, time.time()),
    )
    return cur.lastrowid

  async def check_domain_account(self, username, password):
    row = self.one("SELECT * FROM domain_accounts WHERE username = ?", username)
    salt = row["salt"] if row else b"no such name 16b"
    hashed = await asyncio.to_thread(_scrypt, password, salt)
    if not row or not hmac.compare_digest(hashed, row["hash"]):
      return None
    # The password can change, or the account end, while the hash is worked out.
    return self.one(
      "SELECT * FROM domain_accounts WHERE id = ? AND hash = ? AND active = 1",
      row["id"],
      row["hash"],
    )

  def set_profile(self, aid, name, email):
    self.q(
      "UPDATE domain_accounts SET name = ?, email = ? WHERE id = ?", name, email, aid
    )

  # `keep` is the session of a visitor changing their own password. False, with
  # nothing changed, if it ended meanwhile, as an admin's reset ends it.
  async def set_password(self, aid, password, keep=None) -> bool:
    salt, hashed = await _hash(password)
    with self._tx():
      if keep and not self.one(
        "SELECT 1 FROM visitor_sessions WHERE cookie_hash = ?", keep["cookie_hash"]
      ):
        return False
      self.q(
        "UPDATE domain_accounts SET salt = ?, hash = ? WHERE id = ?", salt, hashed, aid
      )
      self.end_domain_account_sessions(aid, keep and keep["id"])
    return True

  def set_active(self, aid, active):
    with self._tx():
      self.q("UPDATE domain_accounts SET active = ? WHERE id = ?", int(active), aid)
      if not active:
        self.end_domain_account_sessions(aid)

  def delete_domain_account(self, aid):
    with self._tx():
      self.end_domain_account_sessions(aid)
      self.q("DELETE FROM domain_accounts WHERE id = ?", aid)

  def domain_account_sessions(self, aid):
    rows = self.q(
      SESSIONS + " WHERE v.domain_account_id = ? ORDER BY v.last_seen DESC", aid
    )
    return [row for row in rows if self._live(row)]

  def grants_of(self, aid):
    return self.q("SELECT * FROM grants WHERE domain_account_id = ? ORDER BY app", aid)

  # Unlike unlink_host_for, lets go of the app sessions too: the next sign-in
  # may be as another account, and must not carry on one of these.
  def _end_app_links(self, app, sessions, *args):
    self.q(
      f"DELETE FROM host_links WHERE app = ? AND visitor_session_id IN ({sessions})",
      app,
      *args,
    )
    self.q(
      "UPDATE app_sessions SET visitor_session_id = NULL"
      f" WHERE app = ? AND visitor_session_id IN ({sessions})",
      app,
      *args,
    )
    self._notify_ended()

  def _end_domain_account_links(self, aid, app):
    self._end_app_links(
      app, "SELECT id FROM visitor_sessions WHERE domain_account_id = ?", aid
    )

  def put_grant(self, aid, app, app_account):
    with self._tx():
      self._end_domain_account_links(aid, app)
      self.q(
        "INSERT OR REPLACE INTO grants (domain_account_id, app, app_account)"
        " VALUES (?, ?, ?)",
        aid,
        app,
        app_account,
      )

  def delete_grant(self, aid, app):
    with self._tx():
      self._end_domain_account_links(aid, app)
      self.q("DELETE FROM grants WHERE domain_account_id = ? AND app = ?", aid, app)

  def new_visitor_session(self, address, user_agent, domain_account_id=None):
    token, now = secrets.token_urlsafe(32), time.time()
    cur = self._conn.execute(
      "INSERT INTO visitor_sessions"
      " (cookie_hash, created, last_seen, address, user_agent, domain_account_id)"
      " VALUES (?, ?, ?, ?, ?, ?)",
      (digest(token), now, now, address, user_agent, domain_account_id),
    )
    return token, cur.lastrowid

  def visitor_session(self, token):
    if not token:
      return None
    session = self._live(self.one(SESSIONS + " WHERE v.cookie_hash = ?", digest(token)))
    if session:
      self.touch_if_stale(session["id"])
    return session

  def visitor_session_by_id(self, sid):
    return self._live(self.one(SESSIONS + " WHERE v.id = ?", sid))

  def _oldest_live(self, now=None):
    return (now if now is not None else time.time()) - self.settings[
      "session_days"
    ] * 86400

  def _live(self, row):
    if not row:
      return None
    if row["last_seen"] < self._oldest_live():
      self.end_visitor_session(row["id"])
      return None
    return row

  def touch_if_stale(self, sid: int, now: float | None = None) -> None:
    now = now if now is not None else time.time()
    if now - self._written.get(sid, 0) >= 60:
      self.q("UPDATE visitor_sessions SET last_seen = ? WHERE id = ?", now, sid)
      for old in [k for k, t in self._written.items() if now - t >= 60]:
        del self._written[old]
      self._written[sid] = now

  def auth_lookup(
    self, token: str | None, app: str, host: str, *, navigating: bool
  ) -> AuthResult | None:
    if not token:
      return None
    row = self.one(
      "SELECT h.visitor_session_id, h.expires, v.last_seen, v.domain_account_id,"
      " g.app AS grant_app, g.app_account AS grant_app_account,"
      " s.app AS sign_in_app, p.app_account AS passcode_app_account"
      " FROM host_links h"
      " JOIN visitor_sessions v ON v.id = h.visitor_session_id"
      " LEFT JOIN grants g"
      "   ON g.domain_account_id = v.domain_account_id AND g.app = h.app"
      " LEFT JOIN sign_ins s"
      "   ON v.domain_account_id IS NULL AND s.visitor_session_id = h.visitor_session_id AND s.app = h.app"
      " LEFT JOIN passcodes p ON p.id = s.passcode_id"
      " WHERE h.cookie_hash = ? AND h.app = ? AND h.host = ?",
      digest(token),
      app,
      host,
    )
    if not row:
      return None
    now = time.time()
    # Only a page load ends an expired app session, so the browser can take a new one.
    if row["expires"] and row["expires"] < now and navigating:
      return None
    if row["last_seen"] < self._oldest_live(now):
      self.end_visitor_session(row["visitor_session_id"])
      return None
    self.touch_if_stale(row["visitor_session_id"], now)
    if row["domain_account_id"] is not None:
      return (
        AuthResult(row["grant_app_account"]) if row["grant_app"] is not None else None
      )
    return (
      AuthResult(row["passcode_app_account"])
      if row["sign_in_app"] is not None
      else None
    )

  # Every way a visitor session ends comes here. Its app sessions are unlinked
  # for the sweep to end, not kept: SQLite can reuse the id.
  def _end_visitor_sessions(self, where, *args):
    with self._tx():
      ids = [
        row["id"]
        for row in self.q(f"SELECT id FROM visitor_sessions WHERE {where}", *args)
      ]
      if not ids:
        return
      self.q(
        "UPDATE app_sessions SET visitor_session_id = NULL WHERE visitor_session_id IN"
        f" (SELECT id FROM visitor_sessions WHERE {where})",
        *args,
      )
      self.q(f"DELETE FROM visitor_sessions WHERE {where}", *args)
    for sid in ids:
      self._written.pop(sid, None)
    self._notify_ended()

  def end_visitor_session(self, sid):
    self._end_visitor_sessions("id = ?", sid)

  def end_dead_visitor_sessions(self):
    self._end_visitor_sessions("last_seen < ?", self._oldest_live())

  def end_domain_account_sessions(self, aid, keep=None):
    self._end_visitor_sessions("domain_account_id = ? AND id IS NOT ?", aid, keep)

  def visitor_sessions(self):
    rows = self.q(SESSIONS + " ORDER BY v.last_seen DESC")
    return [(row, self.session_sign_ins(row["id"])) for row in rows if self._live(row)]

  def session_sign_ins(self, sid):
    return self.q(
      "SELECT s.app, p.name AS passcode, p.app_account FROM sign_ins s"
      " JOIN passcodes p ON p.id = s.passcode_id"
      " WHERE s.visitor_session_id = ? ORDER BY s.app",
      sid,
    )

  def has_way_in(self, app) -> bool:
    return bool(
      self.one("SELECT 1 FROM passcodes WHERE app = ?", app)
      or self.one("SELECT 1 FROM grants WHERE app = ?", app)
    )

  def passcode_counts(self):
    rows = self.q("SELECT app, count(*) AS n FROM passcodes GROUP BY app")
    return {row["app"]: row["n"] for row in rows}

  def grant_counts(self):
    rows = self.q("SELECT app, count(*) AS n FROM grants GROUP BY app")
    return {row["app"]: row["n"] for row in rows}

  def passcode_sign_in_counts(self):
    rows = self.q(
      "SELECT passcode_id, count(*) AS n FROM sign_ins GROUP BY passcode_id"
    )
    return {row["passcode_id"]: row["n"] for row in rows}

  def sign_in(self, sid, app, pid):
    with self._tx():
      if self.one(
        "SELECT 1 FROM sign_ins WHERE visitor_session_id = ? AND app = ? AND passcode_id != ?",
        sid,
        app,
        pid,
      ):
        self._end_app_links(app, "SELECT ?", sid)
      self.q(
        "INSERT OR REPLACE INTO sign_ins (visitor_session_id, app, passcode_id, created)"
        " VALUES (?, ?, ?, ?)",
        sid,
        app,
        pid,
        time.time(),
      )

  def sign_in_for(self, session, app):
    if aid := session["domain_account_id"]:
      return self.one(
        "SELECT app_account FROM grants WHERE domain_account_id = ? AND app = ?",
        aid,
        app,
      )
    return self.one(
      "SELECT p.app_account FROM sign_ins s JOIN passcodes p ON p.id = s.passcode_id"
      " WHERE s.visitor_session_id = ? AND s.app = ?",
      session["id"],
      app,
    )

  def link_host(self, sid, app, host, expires=None):
    token = secrets.token_urlsafe(32)
    with self._tx():
      self.q(
        "DELETE FROM host_links WHERE visitor_session_id = ? AND app = ? AND host = ?",
        sid,
        app,
        host,
      )
      self.q(
        "INSERT INTO host_links (cookie_hash, visitor_session_id, app, host, expires)"
        " VALUES (?, ?, ?, ?, ?)",
        digest(token),
        sid,
        app,
        host,
        expires,
      )
    return token

  def unlink_host_for(self, sid, app, host):
    cur = self._conn.execute(
      "DELETE FROM host_links WHERE visitor_session_id = ? AND app = ? AND host = ?",
      (sid, app, host),
    )
    if cur.rowcount > 0:
      self._notify_ended()

  def host_link(self, token):
    if not token:
      return None
    return self.one("SELECT * FROM host_links WHERE cookie_hash = ?", digest(token))

  def app_session(self, sid, app, host):
    row = self.one(
      "SELECT id FROM app_sessions WHERE visitor_session_id = ? AND app = ? AND host = ?",
      sid,
      app,
      host,
    )
    return row["id"] if row else None

  def make_app_session(self, sid, app, host, route):
    self.q(
      "INSERT INTO app_sessions (id, visitor_session_id, app, host, route)"
      " VALUES (?, ?, ?, ?, ?)"
      " ON CONFLICT (visitor_session_id, app, host) DO UPDATE SET route = excluded.route",
      secrets.token_urlsafe(12),
      sid,
      app,
      host,
      route,
    )
    return self.app_session(sid, app, host)

  def detach_app_session(self, sid, app, host):
    cur = self._conn.execute(
      "UPDATE app_sessions SET visitor_session_id = NULL"
      " WHERE visitor_session_id = ? AND app = ? AND host = ?",
      (sid, app, host),
    )
    if cur.rowcount > 0:
      self._notify_ended()
      return True
    return False

  def unlinked_app_sessions(self):
    return self.q(UNLINKED)

  def unlinked_app_session(self, asid):
    return self.one(UNLINKED + " AND a.id = ?", asid)

  def delete_app_session(self, asid):
    self.q("DELETE FROM app_sessions WHERE id = ?", asid)

  def tokens(self):
    return self.q("SELECT id, name, address, created, scope FROM tokens ORDER BY name")

  def add_token(self, name, address="", scope="routes"):
    if name.lower() in RESERVED_TOKEN_NAMES:
      raise ValueError(
        f"{name} is reserved: routes made by kelso or here are marked so."
      )
    if self.one("SELECT 1 FROM tokens WHERE name = ?", name):
      raise ValueError(f"There is already a token named {name}.")
    tid = secrets.token_hex(4)
    key = f"{tid}.{uuid.uuid4()}"
    self._put_token(tid, name, key, address, scope)
    return key

  def set_host_token(self, key):
    self.q("DELETE FROM tokens WHERE name = 'kelso'")
    if key:
      self._put_token("kelso", "kelso", key, THIS_HOST, "all")

  def _put_token(self, tid, name, key, address, scope):
    self.q(
      "INSERT INTO tokens (id, name, key_hash, created, address, scope)"
      " VALUES (?, ?, ?, ?, ?, ?)",
      tid,
      name,
      digest(key),
      time.time(),
      address,
      scope,
    )

  def token_address(self, name):
    row = self.one("SELECT address FROM tokens WHERE name = ?", name)
    return row["address"] if row else ""

  def delete_token(self, tid):
    self.q("DELETE FROM tokens WHERE id = ? AND name != 'kelso'", tid)

  def token(self, key):
    return self.one("SELECT name, scope FROM tokens WHERE key_hash = ?", digest(key))

  def connectors(self):
    return self.q("SELECT * FROM connectors ORDER BY name")

  def is_connector(self, label) -> bool:
    return bool(self.one("SELECT 1 FROM connectors WHERE label = ?", label))

  def add_connector(self, name):
    if self.one("SELECT 1 FROM connectors WHERE name = ?", name):
      raise ValueError(f"There is already a web gateway named {name}.")
    label = "k" + secrets.token_hex(16)
    self.q("INSERT INTO connectors VALUES (?, ?, ?)", name, label, time.time())

  def delete_connector(self, name):
    self.q("DELETE FROM connectors WHERE name = ?", name)

  def new_admin_session(self):
    session = secrets.token_urlsafe(32)
    self.q("INSERT INTO admin_sessions VALUES (?, ?)", digest(session), time.time())
    return session

  def end_admin_sessions(self):
    self.q("DELETE FROM admin_sessions")

  def end_admin_session(self, token):
    self.q("DELETE FROM admin_sessions WHERE cookie_hash = ?", digest(token or ""))

  def admin_session(self, token, slide=True):
    if not token:
      return False
    now = time.time()
    self.q("DELETE FROM admin_sessions WHERE last_seen < ?", now - ADMIN_SECONDS)
    if not slide:
      return bool(
        self.one("SELECT 1 FROM admin_sessions WHERE cookie_hash = ?", digest(token))
      )
    cur = self._conn.execute(
      "UPDATE admin_sessions SET last_seen = ? WHERE cookie_hash = ?",
      (now, digest(token)),
    )
    return cur.rowcount == 1

  def live_visitor_session_count(self):
    return self.one(
      "SELECT count(*) AS n FROM visitor_sessions WHERE last_seen >= ?",
      self._oldest_live(),
    )["n"]

  def add_sign_in_attempt(self, kind, address, app, name, outcome):
    self.q(
      "INSERT INTO sign_in_attempts (t, kind, address, app, name, outcome)"
      " VALUES (?, ?, ?, ?, ?, ?)",
      int(time.time()),
      kind,
      address,
      app,
      name,
      outcome,
    )

  # Called off the event loop, so it opens its own connection.
  def record_traffic(self, counts, now):
    conn = sqlite3.connect(self.path)
    try:
      conn.execute("PRAGMA busy_timeout = 5000")
      with conn:
        conn.executemany(
          "INSERT INTO traffic (hour, address, host, requests, errors)"
          " VALUES (?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET"
          " requests = requests + excluded.requests, errors = errors + excluded.errors",
          [(*key, *n) for key, n in counts.items()],
        )
        conn.execute("DELETE FROM traffic WHERE hour < ?", (now - KEEP,))
        conn.execute("DELETE FROM sign_in_attempts WHERE t < ?", (now - KEEP,))
    finally:
      conn.close()

  def traffic_totals(self, since):
    row = self.one(
      "SELECT coalesce(sum(requests), 0) AS r, coalesce(sum(errors), 0) AS e"
      " FROM traffic WHERE hour >= ?",
      since,
    )
    return row["r"], row["e"]

  def failed_sign_in_count(self, since):
    return self.one(
      "SELECT count(*) AS n FROM sign_in_attempts WHERE t >= ? AND outcome != 'ok'",
      since,
    )["n"]

  def top_addresses(self, since, limit=10):
    return self.q(
      "SELECT address, sum(requests) AS requests, sum(errors) AS errors"
      " FROM traffic WHERE hour >= ? GROUP BY address"
      " ORDER BY requests DESC, address LIMIT ?",
      since,
      limit,
    )

  def failed_sign_ins(self, since, limit=20):
    return self.q(
      "SELECT * FROM sign_in_attempts WHERE t >= ? AND outcome != 'ok'"
      " ORDER BY t DESC, rowid DESC LIMIT ?",
      since,
      limit,
    )


if __name__ == "__main__":
  migrate()
