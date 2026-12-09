"""The gateway's state in SQLite: routes, access, passcodes, domain accounts, grants, tokens, sessions.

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

from yoyo import get_backend, read_migrations

PATH = Path(os.environ.get("GW_DATA", "/data")) / "gateway.db"
MIGRATIONS = Path(__file__).parent / "migrations"
# What the Settings page sets, with the value each has until it is set.
DEFAULTS = {
  "session_days": 14,
  "attempts_per_minute": 5,
  "attempts_per_minute_global": 20,
  # Shown above the sign-in form; empty says "Welcome to <domain>".
  "welcome": "",
}
settings = dict(DEFAULTS)
ADMIN_SECONDS = 12 * 3600

# Set on every connection. cache_size is in KiB when negative (64 MB);
# mmap_size is in bytes (256 MB). Both are ceilings, not allocations.
PRAGMAS = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;
PRAGMA cache_size = -64000;
PRAGMA mmap_size = 268435456;
PRAGMA temp_store = MEMORY;
"""

_conn: sqlite3.Connection | None = None
# Goes up whenever routes or apps change, for whoever caches them.
routes_version = 0


def migrate(path=PATH):
  path.parent.mkdir(parents=True, exist_ok=True)
  backend = get_backend(f"sqlite:///{path}")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(read_migrations(str(MIGRATIONS))))


def connect(path=PATH):
  global _conn, routes_version
  routes_version += 1
  # One thread at a time uses it: the server's event loop, or a test's own thread.
  _conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
  _conn.row_factory = sqlite3.Row
  _conn.executescript(PRAGMAS)
  settings.update(DEFAULTS)
  settings.update({row["name"]: row["value"] for row in q("SELECT * FROM settings")})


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


async def _hash(value):
  """A new salt and the value's hash under it, worked out off the event loop.

  Only this and match_passcode leave the loop's thread, and neither touches the
  connection there: a transaction belongs to the connection, not to a thread.
  """
  salt = secrets.token_bytes(16)
  return salt, await asyncio.to_thread(_scrypt, value, salt)


def set_setting(name, value):
  q("INSERT OR REPLACE INTO settings (name, value) VALUES (?, ?)", name, value)
  settings[name] = value


def routes():
  return q("SELECT * FROM routes ORDER BY subdomain")


def route(subdomain):
  return one("SELECT * FROM routes WHERE subdomain = ?", subdomain)


def app_routes(app):
  return q("SELECT * FROM routes WHERE app = ? ORDER BY subdomain", app)


def apps_meta():
  return {
    row["app"]: {
      "level": row["sign_in_level"],
      "header_names": json.loads(row["header_names"]),
      "accounts": json.loads(row["accounts"]),
    }
    for row in q("SELECT * FROM apps")
  }


def put_route(subdomain, app, domain, address, port, scheme, sign_in, made_by):
  level = sign_in.get("level") if sign_in else None
  header_names = json.dumps(sign_in.get("header_names", [])) if sign_in else "[]"
  accounts = json.dumps(sign_in.get("accounts", [])) if sign_in else "[]"
  global routes_version
  routes_version += 1
  with _tx():
    q(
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
    q(
      "INSERT OR REPLACE INTO apps (app, sign_in_level, header_names, accounts)"
      " VALUES (?, ?, ?, ?)",
      app,
      level,
      header_names,
      accounts,
    )


def delete_route(subdomain):
  """Delete a route. Returns the app id if it was removed (no routes left), else None."""
  global routes_version
  routes_version += 1
  with _tx():
    row = route(subdomain)
    if not row:
      return None
    app = row["app"]
    q("DELETE FROM routes WHERE subdomain = ?", subdomain)
    q(
      "DELETE FROM host_links WHERE app = ? AND host = ?",
      app,
      f"{subdomain}.{row['domain']}",
    )
    if not one("SELECT 1 FROM routes WHERE app = ?", app):
      q("DELETE FROM apps WHERE app = ?", app)
      end_app_sign_ins(app)
      return app
    return None


def all_access():
  return {row["app"]: row["access"] for row in q("SELECT * FROM access")}


def access(app):
  row = one("SELECT access FROM access WHERE app = ?", app)
  return row["access"] if row else "pass"


def set_access(app, value):
  with _tx():
    q("INSERT OR REPLACE INTO access (app, access) VALUES (?, ?)", app, value)
    if value != "passcode":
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


async def match_passcode(app, value):
  """The app's passcode whose value this is, or None. Checks every one."""
  return await asyncio.to_thread(match_passcode_rows, app_passcodes(app), value)


async def add_passcode(app, name, value, account):
  if await match_passcode(app, value):
    raise ValueError(f"Another passcode on {app} already has that value")
  salt, hashed = await _hash(value)
  if one("SELECT 1 FROM passcodes WHERE app = ? AND name = ?", app, name):
    raise ValueError(f"{app} already has a passcode named {name}")
  q(
    "INSERT INTO passcodes (app, name, salt, hash, account, created)"
    " VALUES (?, ?, ?, ?, ?, ?)",
    app,
    name,
    salt,
    hashed,
    account,
    time.time(),
  )


async def change_passcode(pid, value):
  row = passcode(pid)
  if not row:
    raise ValueError("That passcode no longer exists.")
  match = await match_passcode(row["app"], value)
  if match and match["id"] != pid:
    raise ValueError(f"Another passcode on {row['app']} already has that value")
  salt, hashed = await _hash(value)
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
    q("DELETE FROM grants WHERE app = ?", app)
    q("DELETE FROM access WHERE app = ?", app)
    q("DELETE FROM app_sessions WHERE app = ?", app)


def domain_accounts():
  """Every domain account, with how many grants and live visitor sessions it has."""
  return q(
    "SELECT d.id, d.username, d.name, d.email, d.active, d.created,"
    " (SELECT count(*) FROM grants g WHERE g.domain_account_id = d.id) AS grants,"
    " (SELECT count(*) FROM visitor_sessions v"
    "  WHERE v.domain_account_id = d.id AND v.last_seen >= ?) AS browsers"
    " FROM domain_accounts d ORDER BY d.username",
    _oldest_live(),
  )


def domain_account(aid):
  return one(
    "SELECT id, username, name, email, active, created FROM domain_accounts"
    " WHERE id = ?",
    aid,
  )


async def add_domain_account(username, name, password):
  """Adds a domain account and returns its id."""
  salt, hashed = await _hash(password)
  if one("SELECT 1 FROM domain_accounts WHERE username = ?", username):
    raise ValueError(f"There is already a domain account named {username}.")
  cur = _conn.execute(
    "INSERT INTO domain_accounts (username, name, salt, hash, created)"
    " VALUES (?, ?, ?, ?, ?)",
    (username, name, salt, hashed, time.time()),
  )
  return cur.lastrowid


async def check_domain_account(username, password):
  """The active domain account with this name and password, or None. As slow for any name."""
  row = one("SELECT * FROM domain_accounts WHERE username = ?", username)
  salt = row["salt"] if row else b"no such name 16b"
  hashed = await asyncio.to_thread(_scrypt, password, salt)
  right = row and hmac.compare_digest(hashed, row["hash"])
  return row if right and row["active"] else None


def set_profile(aid, name, email):
  q("UPDATE domain_accounts SET name = ?, email = ? WHERE id = ?", name, email, aid)


async def set_password(aid, password, keep=None):
  """Changes a domain account's password and ends its sessions, all but session `keep`."""
  salt, hashed = await _hash(password)
  with _tx():
    q("UPDATE domain_accounts SET salt = ?, hash = ? WHERE id = ?", salt, hashed, aid)
    end_domain_account_sessions(aid, keep)


def set_active(aid, active):
  """Deactivating ends the domain account's sessions; it cannot sign in until active."""
  with _tx():
    q("UPDATE domain_accounts SET active = ? WHERE id = ?", int(active), aid)
    if not active:
      end_domain_account_sessions(aid)


def delete_domain_account(aid):
  with _tx():
    end_domain_account_sessions(aid)
    q("DELETE FROM domain_accounts WHERE id = ?", aid)


def domain_account_sessions(aid):
  rows = q(SESSIONS + " WHERE v.domain_account_id = ? ORDER BY v.last_seen DESC", aid)
  return [row for row in rows if _live(row)]


def grants_of(aid):
  return q("SELECT * FROM grants WHERE domain_account_id = ? ORDER BY app", aid)


def grant_for(aid, app):
  return one("SELECT * FROM grants WHERE domain_account_id = ? AND app = ?", aid, app)


def _unlink(aid, app):
  q(
    "DELETE FROM host_links WHERE app = ? AND session_id IN"
    " (SELECT id FROM visitor_sessions WHERE domain_account_id = ?)",
    app,
    aid,
  )


def put_grant(aid, app, account):
  """Grants a domain account an app; its browsers link to the app again."""
  with _tx():
    _unlink(aid, app)
    q(
      "INSERT OR REPLACE INTO grants (domain_account_id, app, account)"
      " VALUES (?, ?, ?)",
      aid,
      app,
      account,
    )


def delete_grant(aid, app):
  with _tx():
    _unlink(aid, app)
    q("DELETE FROM grants WHERE domain_account_id = ? AND app = ?", aid, app)


# A visitor session with its domain account's username, when it has one.
SESSIONS = (
  "SELECT v.*, d.username FROM visitor_sessions v"
  " LEFT JOIN domain_accounts d ON d.id = v.domain_account_id"
)


def new_visitor_session(address, user_agent, domain_account_id=None):
  token, now = secrets.token_urlsafe(32), time.time()
  cur = _conn.execute(
    "INSERT INTO visitor_sessions"
    " (cookie_hash, created, last_seen, address, user_agent, domain_account_id)"
    " VALUES (?, ?, ?, ?, ?, ?)",
    (digest(token), now, now, address, user_agent, domain_account_id),
  )
  return token, cur.lastrowid


def visitor_session(token):
  """The live visitor session for this cookie, or None. Deletes a dead one."""
  if not token:
    return None
  return _live(one(SESSIONS + " WHERE v.cookie_hash = ?", digest(token)))


def visitor_session_by_id(sid):
  return _live(one(SESSIONS + " WHERE v.id = ?", sid))


def _oldest_live():
  """The `last_seen` before which a visitor session has run out."""
  return time.time() - settings["session_days"] * 86400


def _live(row):
  if not row:
    return None
  if row["last_seen"] < _oldest_live():
    end_visitor_session(row["id"])
    return None
  return row


def touch_visitor_session(sid):
  q("UPDATE visitor_sessions SET last_seen = ? WHERE id = ?", time.time(), sid)


def _end_visitor_sessions(where, *args):
  """Ends the visitor sessions the SQL `where` matches. Every way one ends comes here.

  Their app sessions are left without a visitor session, for the sweep to end:
  SQLite can give the next visitor session the same id.
  """
  with _tx():
    q(
      "UPDATE app_sessions SET session_id = NULL WHERE session_id IN"
      f" (SELECT id FROM visitor_sessions WHERE {where})",
      *args,
    )
    q(f"DELETE FROM visitor_sessions WHERE {where}", *args)


def end_visitor_session(sid):
  _end_visitor_sessions("id = ?", sid)


def end_dead_visitor_sessions():
  _end_visitor_sessions("last_seen < ?", _oldest_live())


def end_domain_account_sessions(aid, keep=None):
  _end_visitor_sessions("domain_account_id = ? AND id IS NOT ?", aid, keep)


def visitor_sessions():
  """Each live visitor session, with the apps and passcode names it signed in with."""
  rows = q(SESSIONS + " ORDER BY v.last_seen DESC")
  return [(row, session_sign_ins(row["id"])) for row in rows if _live(row)]


def session_sign_ins(sid):
  return q(
    "SELECT s.app, p.name AS passcode, p.account FROM sign_ins s"
    " JOIN passcodes p ON p.id = s.passcode_id"
    " WHERE s.session_id = ? ORDER BY s.app",
    sid,
  )


def passcode_counts():
  """How many passcodes each app has."""
  rows = q("SELECT app, count(*) AS n FROM passcodes GROUP BY app")
  return {row["app"]: row["n"] for row in rows}


def grant_counts():
  """How many domain accounts each app is granted to."""
  rows = q("SELECT app, count(*) AS n FROM grants GROUP BY app")
  return {row["app"]: row["n"] for row in rows}


def passcode_sign_in_counts():
  rows = q("SELECT passcode_id, count(*) AS n FROM sign_ins GROUP BY passcode_id")
  return {row["passcode_id"]: row["n"] for row in rows}


def sign_in(sid, app, pid):
  q(
    "INSERT OR REPLACE INTO sign_ins (session_id, app, passcode_id, created)"
    " VALUES (?, ?, ?, ?)",
    sid,
    app,
    pid,
    time.time(),
  )


def sign_in_for(session, app):
  """The account mapping that lets this visitor session into the app, or None.

  A session is a domain account's, let in by a grant, or else one that typed passcodes.
  """
  if aid := session["domain_account_id"]:
    return one(
      "SELECT account FROM grants WHERE domain_account_id = ? AND app = ?", aid, app
    )
  return one(
    "SELECT p.account FROM sign_ins s JOIN passcodes p ON p.id = s.passcode_id"
    " WHERE s.session_id = ? AND s.app = ?",
    session["id"],
    app,
  )


def link_host(sid, app, host, expires=None):
  """A new host cookie for this browser. `expires` is when to start its app session again."""
  token = secrets.token_urlsafe(32)
  with _tx():
    q(
      "DELETE FROM host_links WHERE session_id = ? AND app = ? AND host = ?",
      sid,
      app,
      host,
    )
    q(
      "INSERT INTO host_links (cookie_hash, session_id, app, host, expires)"
      " VALUES (?, ?, ?, ?, ?)",
      digest(token),
      sid,
      app,
      host,
      expires,
    )
  return token


def unlink_host_for(sid, app, host):
  q(
    "DELETE FROM host_links WHERE session_id = ? AND app = ? AND host = ?",
    sid,
    app,
    host,
  )


def host_link(token):
  if not token:
    return None
  return one("SELECT * FROM host_links WHERE cookie_hash = ?", digest(token))


def app_session(sid, app, host):
  """The id of this browser's app session on the app's host, or None."""
  row = one(
    "SELECT id FROM app_sessions WHERE session_id = ? AND app = ? AND host = ?",
    sid,
    app,
    host,
  )
  return row["id"] if row else None


def make_app_session(sid, app, host):
  """The id of this browser's app session on the app's host, made if it has none."""
  q(
    "INSERT OR IGNORE INTO app_sessions (id, session_id, app, host) VALUES (?, ?, ?, ?)",
    secrets.token_urlsafe(12),
    sid,
    app,
    host,
  )
  return app_session(sid, app, host)


def detach_app_session(sid, app, host):
  """Leaves this browser's app session on the host, if any, for the sweep to end."""
  cur = _conn.execute(
    "UPDATE app_sessions SET session_id = NULL"
    " WHERE session_id = ? AND app = ? AND host = ?",
    (sid, app, host),
  )
  return cur.rowcount > 0


# An app session whose browser is no longer linked to its host: one to end.
UNLINKED = (
  "SELECT * FROM app_sessions a WHERE (a.session_id IS NULL OR NOT EXISTS"
  " (SELECT 1 FROM host_links h WHERE h.session_id = a.session_id"
  " AND h.app = a.app AND h.host = a.host))"
)


def unlinked_app_sessions():
  return q(UNLINKED)


def unlinked_app_session(asid):
  return one(UNLINKED + " AND a.id = ?", asid)


def delete_app_session(asid):
  q("DELETE FROM app_sessions WHERE id = ?", asid)


# What the route API records for kelso's own token and for the admin page; no
# token made on the Settings page may take either name.
RESERVED_TOKEN_NAMES = {"kelso", "admin"}
# A token's address when its apps are on the gateway's own host. Not a host name.
THIS_HOST = "this host"


def tokens():
  return q("SELECT id, name, address, created FROM tokens ORDER BY name")


def add_token(name, address=""):
  """A new token's key, "<id>.<uuid>". Only its hash is kept."""
  if name.lower() in RESERVED_TOKEN_NAMES:
    raise ValueError(f"{name} is reserved: routes made by kelso or here are marked so.")
  if one("SELECT 1 FROM tokens WHERE name = ?", name):
    raise ValueError(f"There is already a token named {name}.")
  tid = secrets.token_hex(4)
  key = f"{tid}.{uuid.uuid4()}"
  _put_token(tid, name, key, address)
  return key


def set_host_token(key):
  """Make `key` the token of this host's kelso, or with no key, leave it none."""
  q("DELETE FROM tokens WHERE name = 'kelso'")
  if key:
    _put_token("kelso", "kelso", key, THIS_HOST)


def _put_token(tid, name, key, address):
  q(
    "INSERT INTO tokens (id, name, key_hash, created, address) VALUES (?, ?, ?, ?, ?)",
    tid,
    name,
    digest(key),
    time.time(),
    address,
  )


def token_address(name):
  """Where a token's apps are: THIS_HOST, another host's address, or "" for neither."""
  row = one("SELECT address FROM tokens WHERE name = ?", name)
  return row["address"] if row else ""


def delete_token(tid):
  q("DELETE FROM tokens WHERE id = ? AND name != 'kelso'", tid)


def token_name(key):
  """The name of the token whose key this is, or None."""
  row = one("SELECT name FROM tokens WHERE key_hash = ?", digest(key))
  return row["name"] if row else None


def new_admin_session():
  """A new admin session's cookie."""
  session = secrets.token_urlsafe(32)
  q("INSERT INTO admin_sessions VALUES (?, ?)", digest(session), time.time())
  return session


def end_admin_sessions():
  """Signs every admin out; run at start, so a changed admin_password takes effect."""
  q("DELETE FROM admin_sessions")


def end_admin_session(token):
  q("DELETE FROM admin_sessions WHERE cookie_hash = ?", digest(token or ""))


def admin_session(token, slide=True):
  """Whether this cookie is a live admin session; slides it if so, unless told not to."""
  if not token:
    return False
  now = time.time()
  q("DELETE FROM admin_sessions WHERE last_seen < ?", now - ADMIN_SECONDS)
  if not slide:
    return bool(
      one("SELECT 1 FROM admin_sessions WHERE cookie_hash = ?", digest(token))
    )
  cur = _conn.execute(
    "UPDATE admin_sessions SET last_seen = ? WHERE cookie_hash = ?",
    (now, digest(token)),
  )
  return cur.rowcount == 1


if __name__ == "__main__":
  migrate()
