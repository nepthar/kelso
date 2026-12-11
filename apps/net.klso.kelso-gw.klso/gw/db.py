"""The gateway's state in SQLite: routes, access, passcodes, domain accounts, grants, tokens, sessions, sign-in attempts, traffic.

Every cookie and token is stored as its SHA-256 hash; passcodes and domain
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
# What the Settings page sets, with the value each has until it is set.
DEFAULTS = {
  "session_days": 14,
  # Wrong guesses a minute: at one app's passcodes, and at one domain account's password.
  "passcode_attempts_per_minute": 20,
  "password_attempts_per_minute": 5,
  # Shown above the sign-in form; empty says "Welcome to <domain>".
  "welcome": "",
}
ADMIN_SECONDS = 12 * 3600
# How long sign-in attempts and traffic are kept.
KEEP = 30 * 86400

# Set on every connection. cache_size is in KiB when negative (16 MB);
# mmap_size is in bytes (64 MB). Both are ceilings, not allocations, and fit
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

# A visitor session with its domain account's username, when it has one.
SESSIONS = (
  "SELECT v.*, d.username FROM visitor_sessions v"
  " LEFT JOIN domain_accounts d ON d.id = v.domain_account_id"
)

# An app session whose browser is no longer linked to its host: one to end.
UNLINKED = (
  "SELECT * FROM app_sessions a WHERE (a.session_id IS NULL OR NOT EXISTS"
  " (SELECT 1 FROM host_links h WHERE h.session_id = a.session_id"
  " AND h.app = a.app AND h.host = a.host))"
)

# What the route API records for kelso's own token and for the admin page; no
# token made on the Settings page may take either name.
RESERVED_TOKEN_NAMES = {"kelso", "admin"}
# A token's address when its apps are on the gateway's own host. Not a host name.
THIS_HOST = "this host"


class Access(NamedTuple):
  """An app's row on the Routes page: its auth gateway switch and its pause button."""

  auth: bool = False
  paused: bool = False


class AuthResult(NamedTuple):
  """Outcome of a single-query forward-auth check: the mapped app account, or None."""

  account: str | None


def migrate(path=PATH):
  path.parent.mkdir(parents=True, exist_ok=True)
  backend = get_backend(f"sqlite:///{path}")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(read_migrations(str(MIGRATIONS))))


def digest(token):
  return hashlib.sha256(token.encode()).hexdigest()


def _scrypt(value, salt):
  return hashlib.scrypt(value.encode(), salt=salt, n=2**14, r=8, p=1)


async def _hash(value):
  """A new salt and the value's hash under it, worked out off the event loop.

  Only this and match_passcode/check_domain_account leave the loop's thread,
  and none touch the connection there: a transaction belongs to the connection.
  """
  salt = secrets.token_bytes(16)
  return salt, await asyncio.to_thread(_scrypt, value, salt)


def match_passcode_rows(rows, value):
  """The passcode row whose value this is, or None. Checks every one."""
  found = None
  for row in rows:
    if hmac.compare_digest(_scrypt(value, row["salt"]), row["hash"]):
      found = found or row
  return found


class Store:
  """One SQLite connection and its in-memory caches (settings, access, touch debounce)."""

  def __init__(self, path: Path):
    self.path = path
    self._on_sign_ins_ended = None
    self._conn: sqlite3.Connection | None = None
    # Goes up whenever routes or apps change, for RouteCache.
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
    # One thread at a time uses it: the server's event loop, or a test's own thread.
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
      row["app"]: Access(bool(row["auth"]), bool(row["paused"]))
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

  def routes(self):
    return self.q("SELECT * FROM routes ORDER BY subdomain")

  def route(self, subdomain):
    return self.one("SELECT * FROM routes WHERE subdomain = ?", subdomain)

  def app_routes(self, app):
    return self.q("SELECT * FROM routes WHERE app = ? ORDER BY subdomain", app)

  def apps_meta(self):
    return {
      row["app"]: {
        "level": row["sign_in_level"],
        "header_names": json.loads(row["header_names"]),
        "accounts": json.loads(row["accounts"]),
        "open_paths": json.loads(row["open_paths"]),
      }
      for row in self.q("SELECT * FROM apps")
    }

  def put_route(self, subdomain, app, domain, address, port, scheme, sign_in, made_by):
    level = sign_in.get("level") if sign_in else None
    header_names = json.dumps(sign_in.get("header_names", [])) if sign_in else "[]"
    accounts = json.dumps(sign_in.get("accounts", [])) if sign_in else "[]"
    open_paths = json.dumps(sign_in.get("open_paths", [])) if sign_in else "[]"
    self.routes_version += 1
    with self._tx():
      self.q(
        "INSERT OR REPLACE INTO routes"
        " (subdomain, app, domain, address, port, scheme, made_by)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        subdomain,
        app,
        domain,
        address,
        port,
        scheme,
        made_by,
      )
      self.q(
        "INSERT OR REPLACE INTO apps"
        " (app, sign_in_level, header_names, accounts, open_paths)"
        " VALUES (?, ?, ?, ?, ?)",
        app,
        level,
        header_names,
        accounts,
        open_paths,
      )

  def delete_route(self, subdomain):
    """Delete a route. Returns the app id if it was removed (no routes left), else None."""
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
        self.q("DELETE FROM apps WHERE app = ?", app)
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
      "INSERT OR REPLACE INTO access (app, auth, paused) VALUES (?, ?, ?)",
      app,
      int(access.auth),
      int(access.paused),
    )
    self._access[app] = access

  def set_auth(self, app, on: bool):
    """Turns an app's auth gateway on or off; off signs its visitors out."""
    with self._tx():
      self._set_access(app, self.access(app)._replace(auth=on))
      if not on:
        self.end_app_sign_ins(app)

  def set_paused(self, app, paused: bool):
    with self._tx():
      self._set_access(app, self.access(app)._replace(paused=paused))

  def passcodes(self):
    return self.q("SELECT id, app, name, account FROM passcodes ORDER BY app, name")

  def passcode(self, pid):
    return self.one("SELECT id, app, name, account FROM passcodes WHERE id = ?", pid)

  def app_passcodes(self, app):
    return self.q("SELECT * FROM passcodes WHERE app = ? ORDER BY id", app)

  async def match_passcode(self, app, value):
    """The app's passcode whose value this is, or None. Checks every one."""
    return await asyncio.to_thread(match_passcode_rows, self.app_passcodes(app), value)

  async def add_passcode(self, app, name, value, account):
    if await self.match_passcode(app, value):
      raise ValueError(f"Another passcode on {app} already has that value")
    salt, hashed = await _hash(value)
    if self.one("SELECT 1 FROM passcodes WHERE app = ? AND name = ?", app, name):
      raise ValueError(f"{app} already has a passcode named {name}")
    self.q(
      "INSERT INTO passcodes (app, name, salt, hash, account, created)"
      " VALUES (?, ?, ?, ?, ?, ?)",
      app,
      name,
      salt,
      hashed,
      account,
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
      self.q(
        "DELETE FROM host_links WHERE (session_id, app) IN"
        " (SELECT session_id, app FROM sign_ins WHERE passcode_id = ?)",
        pid,
      )
      self.q("DELETE FROM sign_ins WHERE passcode_id = ?", pid)
    self._notify_ended()

  def end_app_sign_ins(self, app):
    with self._tx():
      self.q("DELETE FROM host_links WHERE app = ?", app)
      self.q("DELETE FROM sign_ins WHERE app = ?", app)
    self._notify_ended()

  def forget_app(self, app):
    with self._tx():
      self.end_app_sign_ins(app)
      self.q("DELETE FROM passcodes WHERE app = ?", app)
      self.q("DELETE FROM grants WHERE app = ?", app)
      self.q("DELETE FROM access WHERE app = ?", app)
      self.q("DELETE FROM app_sessions WHERE app = ?", app)
      self._access.pop(app, None)

  def domain_accounts(self):
    """Every domain account, with how many grants and live visitor sessions it has."""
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
    """Adds a domain account and returns its id."""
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
    """The active domain account with this name and password, or None. As slow for any name."""
    row = self.one("SELECT * FROM domain_accounts WHERE username = ?", username)
    salt = row["salt"] if row else b"no such name 16b"
    hashed = await asyncio.to_thread(_scrypt, password, salt)
    right = row and hmac.compare_digest(hashed, row["hash"])
    return row if right and row["active"] else None

  def set_profile(self, aid, name, email):
    self.q(
      "UPDATE domain_accounts SET name = ?, email = ? WHERE id = ?", name, email, aid
    )

  async def set_password(self, aid, password, keep=None):
    """Changes a domain account's password and ends its sessions, all but session `keep`."""
    salt, hashed = await _hash(password)
    with self._tx():
      self.q(
        "UPDATE domain_accounts SET salt = ?, hash = ? WHERE id = ?", salt, hashed, aid
      )
      self.end_domain_account_sessions(aid, keep)

  def set_active(self, aid, active):
    """Deactivating ends the domain account's sessions; it cannot sign in until active."""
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

  def grant_for(self, aid, app):
    return self.one(
      "SELECT * FROM grants WHERE domain_account_id = ? AND app = ?", aid, app
    )

  def _unlink(self, aid, app):
    self.q(
      "DELETE FROM host_links WHERE app = ? AND session_id IN"
      " (SELECT id FROM visitor_sessions WHERE domain_account_id = ?)",
      app,
      aid,
    )
    self._notify_ended()

  def put_grant(self, aid, app, account):
    """Grants a domain account an app; its browsers link to the app again."""
    with self._tx():
      self._unlink(aid, app)
      self.q(
        "INSERT OR REPLACE INTO grants (domain_account_id, app, account)"
        " VALUES (?, ?, ?)",
        aid,
        app,
        account,
      )

  def delete_grant(self, aid, app):
    with self._tx():
      self._unlink(aid, app)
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
    """The live visitor session for this cookie, or None. Deletes a dead one."""
    if not token:
      return None
    session = self._live(self.one(SESSIONS + " WHERE v.cookie_hash = ?", digest(token)))
    if session:
      self.touch_if_stale(session["id"])
    return session

  def visitor_session_by_id(self, sid):
    return self._live(self.one(SESSIONS + " WHERE v.id = ?", sid))

  def _oldest_live(self, now=None):
    """The `last_seen` before which a visitor session has run out."""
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
    """Records that a visitor session was just used, at most once a minute."""
    now = now if now is not None else time.time()
    if now - self._written.get(sid, 0) >= 60:
      self.q("UPDATE visitor_sessions SET last_seen = ? WHERE id = ?", now, sid)
      for old in [k for k, t in self._written.items() if now - t >= 60]:
        del self._written[old]
      self._written[sid] = now

  def auth_lookup(
    self, token: str | None, app: str, host: str, *, navigating: bool
  ) -> AuthResult | None:
    """Single-query hot-path check for ForwardAuth: mapped account, or None."""
    if not token:
      return None
    row = self.one(
      "SELECT h.session_id, h.expires, v.last_seen, v.domain_account_id,"
      " g.app AS grant_app, g.account AS grant_account,"
      " s.app AS sign_in_app, p.account AS passcode_account"
      " FROM host_links h"
      " JOIN visitor_sessions v ON v.id = h.session_id"
      " LEFT JOIN grants g"
      "   ON g.domain_account_id = v.domain_account_id AND g.app = h.app"
      " LEFT JOIN sign_ins s"
      "   ON v.domain_account_id IS NULL AND s.session_id = h.session_id AND s.app = h.app"
      " LEFT JOIN passcodes p ON p.id = s.passcode_id"
      " WHERE h.cookie_hash = ? AND h.app = ? AND h.host = ?",
      digest(token),
      app,
      host,
    )
    if not row:
      return None
    now = time.time()
    # An app session past its time is started again the next time the browser
    # opens a page, which can take a new one; its other requests go on as they are.
    if row["expires"] and row["expires"] < now and navigating:
      return None
    if row["last_seen"] < self._oldest_live(now):
      self.end_visitor_session(row["session_id"])
      return None
    self.touch_if_stale(row["session_id"], now)
    if row["domain_account_id"] is not None:
      return AuthResult(row["grant_account"]) if row["grant_app"] is not None else None
    return (
      AuthResult(row["passcode_account"]) if row["sign_in_app"] is not None else None
    )

  def _end_visitor_sessions(self, where, *args):
    """Ends the visitor sessions the SQL `where` matches. Every way one ends comes here.

    Their app sessions are left without a visitor session, for the sweep to end:
    SQLite can give the next visitor session the same id.
    """
    with self._tx():
      ids = [
        row["id"]
        for row in self.q(f"SELECT id FROM visitor_sessions WHERE {where}", *args)
      ]
      if not ids:
        return
      self.q(
        "UPDATE app_sessions SET session_id = NULL WHERE session_id IN"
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
    """Each live visitor session, with the apps and passcode names it signed in with."""
    rows = self.q(SESSIONS + " ORDER BY v.last_seen DESC")
    return [(row, self.session_sign_ins(row["id"])) for row in rows if self._live(row)]

  def session_sign_ins(self, sid):
    return self.q(
      "SELECT s.app, p.name AS passcode, p.account FROM sign_ins s"
      " JOIN passcodes p ON p.id = s.passcode_id"
      " WHERE s.session_id = ? ORDER BY s.app",
      sid,
    )

  def passcode_counts(self):
    """How many passcodes each app has."""
    rows = self.q("SELECT app, count(*) AS n FROM passcodes GROUP BY app")
    return {row["app"]: row["n"] for row in rows}

  def grant_counts(self):
    """How many domain accounts each app is granted to."""
    rows = self.q("SELECT app, count(*) AS n FROM grants GROUP BY app")
    return {row["app"]: row["n"] for row in rows}

  def passcode_sign_in_counts(self):
    rows = self.q(
      "SELECT passcode_id, count(*) AS n FROM sign_ins GROUP BY passcode_id"
    )
    return {row["passcode_id"]: row["n"] for row in rows}

  def sign_in(self, sid, app, pid):
    self.q(
      "INSERT OR REPLACE INTO sign_ins (session_id, app, passcode_id, created)"
      " VALUES (?, ?, ?, ?)",
      sid,
      app,
      pid,
      time.time(),
    )

  def sign_in_for(self, session, app):
    """The account mapping that lets this visitor session into the app, or None.

    A session is a domain account's, let in by a grant, or else one that typed passcodes.
    """
    if aid := session["domain_account_id"]:
      return self.one(
        "SELECT account FROM grants WHERE domain_account_id = ? AND app = ?", aid, app
      )
    return self.one(
      "SELECT p.account FROM sign_ins s JOIN passcodes p ON p.id = s.passcode_id"
      " WHERE s.session_id = ? AND s.app = ?",
      session["id"],
      app,
    )

  def link_host(self, sid, app, host, expires=None):
    """A new host cookie for this browser. `expires` is when to start its app session again."""
    token = secrets.token_urlsafe(32)
    with self._tx():
      self.q(
        "DELETE FROM host_links WHERE session_id = ? AND app = ? AND host = ?",
        sid,
        app,
        host,
      )
      self.q(
        "INSERT INTO host_links (cookie_hash, session_id, app, host, expires)"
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
      "DELETE FROM host_links WHERE session_id = ? AND app = ? AND host = ?",
      (sid, app, host),
    )
    if cur.rowcount > 0:
      self._notify_ended()

  def host_link(self, token):
    if not token:
      return None
    return self.one("SELECT * FROM host_links WHERE cookie_hash = ?", digest(token))

  def app_session(self, sid, app, host):
    """The id of this browser's app session on the app's host, or None."""
    row = self.one(
      "SELECT id FROM app_sessions WHERE session_id = ? AND app = ? AND host = ?",
      sid,
      app,
      host,
    )
    return row["id"] if row else None

  def make_app_session(self, sid, app, host):
    """The id of this browser's app session on the app's host, made if it has none."""
    self.q(
      "INSERT OR IGNORE INTO app_sessions (id, session_id, app, host) VALUES (?, ?, ?, ?)",
      secrets.token_urlsafe(12),
      sid,
      app,
      host,
    )
    return self.app_session(sid, app, host)

  def detach_app_session(self, sid, app, host):
    """Leaves this browser's app session on the host, if any, for the sweep to end."""
    cur = self._conn.execute(
      "UPDATE app_sessions SET session_id = NULL"
      " WHERE session_id = ? AND app = ? AND host = ?",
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
    return self.q("SELECT id, name, address, created FROM tokens ORDER BY name")

  def add_token(self, name, address=""):
    """A new token's key, "<id>.<uuid>". Only its hash is kept."""
    if name.lower() in RESERVED_TOKEN_NAMES:
      raise ValueError(
        f"{name} is reserved: routes made by kelso or here are marked so."
      )
    if self.one("SELECT 1 FROM tokens WHERE name = ?", name):
      raise ValueError(f"There is already a token named {name}.")
    tid = secrets.token_hex(4)
    key = f"{tid}.{uuid.uuid4()}"
    self._put_token(tid, name, key, address)
    return key

  def set_host_token(self, key):
    """Make `key` the token of this host's kelso, or with no key, leave it none."""
    self.q("DELETE FROM tokens WHERE name = 'kelso'")
    if key:
      self._put_token("kelso", "kelso", key, THIS_HOST)

  def _put_token(self, tid, name, key, address):
    self.q(
      "INSERT INTO tokens (id, name, key_hash, created, address) VALUES (?, ?, ?, ?, ?)",
      tid,
      name,
      digest(key),
      time.time(),
      address,
    )

  def token_address(self, name):
    """Where a token's apps are: THIS_HOST, another host's address, or "" for neither."""
    row = self.one("SELECT address FROM tokens WHERE name = ?", name)
    return row["address"] if row else ""

  def delete_token(self, tid):
    self.q("DELETE FROM tokens WHERE id = ? AND name != 'kelso'", tid)

  def token_name(self, key):
    """The name of the token whose key this is, or None."""
    row = self.one("SELECT name FROM tokens WHERE key_hash = ?", digest(key))
    return row["name"] if row else None

  def new_admin_session(self):
    """A new admin session's cookie."""
    session = secrets.token_urlsafe(32)
    self.q("INSERT INTO admin_sessions VALUES (?, ?)", digest(session), time.time())
    return session

  def end_admin_sessions(self):
    """Signs every admin out; run at start, so a changed admin_password takes effect."""
    self.q("DELETE FROM admin_sessions")

  def end_admin_session(self, token):
    self.q("DELETE FROM admin_sessions WHERE cookie_hash = ?", digest(token or ""))

  def admin_session(self, token, slide=True):
    """Whether this cookie is a live admin session; slides it if so, unless told not to."""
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

  def add_sign_in_attempt(self, kind, address, app, account, outcome):
    self.q(
      "INSERT INTO sign_in_attempts (t, kind, address, app, account, outcome)"
      " VALUES (?, ?, ?, ?, ?, ?)",
      int(time.time()),
      kind,
      address,
      app,
      account,
      outcome,
    )

  def record_traffic(self, counts, now):
    """Adds {(hour, address, host): (requests, errors)} and deletes what is past KEEP.

    Runs off the event loop, so on a connection of its own.
    """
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
    """(requests, errors) in the hours that start at or after `since`."""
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
