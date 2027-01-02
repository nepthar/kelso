"""Every cookie and token is stored as its SHA-256 hash; domain accounts'
passwords as scrypt hashes.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

import pyotp
from cryptography.fernet import Fernet, InvalidToken
from yoyo import get_backend, read_migrations

PATH = Path(os.environ.get("GW_DATA", "/data")) / "gateway.db"
MIGRATIONS = Path(__file__).parent / "migrations"
DEFAULTS = {
  "session_days": 14,
  "lockdown_minutes": 5,
  "welcome": "",
}
ADMIN_SECONDS = 12 * 3600
KEEP = 30 * 86400
PASSWORD_LINK_SECONDS = 24 * 3600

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
  " JOIN domain_accounts d ON d.id = v.domain_account_id"
)

UNLINKED = (
  "SELECT * FROM app_sessions a WHERE (a.visitor_session_id IS NULL OR NOT EXISTS"
  " (SELECT 1 FROM host_links h WHERE h.visitor_session_id = a.visitor_session_id"
  " AND h.app = a.app AND h.host = a.host))"
)

RESERVED_TOKEN_NAMES = {"kelso", "admin"}
THIS_HOST = "this host"
# An account's salt and hash when nothing typed may match.
NO_PASSWORD = (b"", b"")


class Scope(StrEnum):
  ANY = "any"
  LAN = "lan"
  INTERNET = "internet"


class Access(NamedTuple):
  paused: bool = False


class AuthResult(NamedTuple):
  account: int
  session: int
  app_account: str | None


def migrate(path=PATH):
  path.parent.mkdir(parents=True, exist_ok=True)
  backend = get_backend(f"sqlite:///{path}")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(read_migrations(str(MIGRATIONS))))


def totp_step(secret, code):
  if len(code) != 6 or not code.isascii() or not code.isdigit():
    return None
  otp = pyotp.TOTP(secret)
  now = int(time.time()) // otp.interval
  for step in (now, now - 1, now + 1):
    if hmac.compare_digest(otp.generate_otp(step), code):
      return step
  return None


def digest(token):
  return hashlib.sha256(token.encode()).hexdigest()


SCRYPT_N = 2**14


def _scrypt(value, salt):
  return hashlib.scrypt(value.encode(), salt=salt, n=SCRYPT_N, r=8, p=1)


# Runs on another thread: never touch the connection there, a transaction owns it.
async def _hash(value):
  salt = secrets.token_bytes(16)
  return salt, await asyncio.to_thread(_scrypt, value, salt)


class Domain(NamedTuple):
  token: str
  relay: bool = False


class Store:
  def __init__(self, path: Path, totp_key: str):
    if not totp_key:
      raise ValueError("Set totp_key in the gateway configuration.")
    key = hashlib.sha256(totp_key.encode()).digest()
    self._cipher = Fernet(base64.urlsafe_b64encode(key))
    self.path = path
    self._on_sign_ins_ended = None
    self._conn: sqlite3.Connection | None = None
    # RouteCache compares this; bump it on any route or app change.
    self.routes_version = 0
    self.grants_version = 0
    self.revisions = {}
    self.changed = asyncio.Event()
    self.settings: dict = dict(DEFAULTS)
    self._access: dict[tuple[str, str], Access] = {}
    self._domains: dict[str, Domain] = {}
    self._sign_in_choice = ""
    self._written: dict[int, float] = {}
    self.connect()

  def invalidate(self, host, app=None):
    """`app` is whose saved settings changed: they matter to open connections
    only while it has the hostname."""
    if app is not None:
      row = self.route(host)
      if row is None or row["app"] != app:
        return
    # Frontend requests keep the revision they started with.
    self.revisions[host] = secrets.token_hex(12)
    self.changed.set()

  def set_on_sign_ins_ended(self, callback) -> None:
    self._on_sign_ins_ended = callback

  def _notify_ended(self) -> None:
    if self._on_sign_ins_ended is not None:
      self._on_sign_ins_ended()

  def connect(self):
    if self._conn is not None:
      self._conn.close()
    self.routes_version += 1
    self.grants_version += 1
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
      (row["app"], row["host"]): Access(bool(row["paused"]))
      for row in self.q("SELECT * FROM access")
    }
    self._domains = {
      row["name"]: Domain(row["dns_token"], bool(row["relay"]))
      for row in self.q("SELECT * FROM domains ORDER BY added")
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

  # By name, each with its DNS token.
  @property
  def domains(self) -> dict[str, Domain]:
    return self._domains

  # The one whose accounts and sign-in host the gateway's sign-in uses.
  @property
  def sign_in_domain(self) -> str:
    return self.settings.get("sign_in_domain", "")

  # The added domain a host name is, or is under: the longest, when one is
  # under another. The frontend's domainOf answers the same.
  def domain_of(self, host: str, domains=None) -> str:
    under = [
      d
      for d in (self._domains if domains is None else domains)
      if host == d or host.endswith("." + d)
    ]
    return max(under, key=len, default="")

  # Stored routes that adding `name` would take from the domain they were
  # registered under.
  def routes_taken_by(self, name: str) -> list[str]:
    after = [*self._domains, name]
    return [
      row["host"]
      for row in self.routes()
      if row["domain"] != name and self.domain_of(row["host"], after) == name
    ]

  def relays(self, host: str) -> bool:
    domain = self._domains.get(self.domain_of(host))
    return bool(domain and domain.relay)

  def signs_in(self, host: str) -> bool:
    return bool(self.sign_in_domain) and self.domain_of(host) == self.sign_in_domain

  def put_domain(self, name, dns_token, relay=False):
    with self._tx():
      self.routes_version += 1
      self.q(
        "INSERT INTO domains (name, dns_token, relay, added) VALUES (?, ?, ?, ?)"
        " ON CONFLICT (name) DO UPDATE SET dns_token = excluded.dns_token, relay = excluded.relay",
        name,
        dns_token,
        relay,
        time.time(),
      )
      self._domains[name] = Domain(dns_token, relay)
      self._settle_sign_in_domain()

  def delete_domain(self, name):
    with self._tx():
      self.routes_version += 1
      self.q("DELETE FROM domains WHERE name = ?", name)
      self._domains.pop(name, None)
      self._settle_sign_in_domain()

  # Every browser signs in again: its cookie was for the old sign-in host,
  # and must not work again if that host comes back.
  def _settle_sign_in_domain(self):
    name = self._sign_in_choice or next(iter(self._domains), "")
    if name not in self._domains:
      name = ""
    if name != self.sign_in_domain:
      self.set_setting("sign_in_domain", name)
      self._end_visitor_sessions("1 = 1")

  # From kelso config. Empty chooses the first domain added.
  def choose_sign_in_domain(self, name):
    with self._tx():
      self._sign_in_choice = name
      self._settle_sign_in_domain()

  def routes(self):
    return self.q("SELECT * FROM routes ORDER BY host")

  def route(self, host):
    return self.one("SELECT * FROM routes WHERE host = ?", host)

  def put_route(
    self,
    host,
    app,
    domain,
    address,
    port,
    scheme,
    sign_in,
    made_by,
    name="main",
    desc="",
    *,
    admin: bool | None = None,
  ):
    with self._tx():
      # The access row survives unregistration, even after the last grant goes.
      first = (app, host) not in self._access
      previous = self.route(host)
      if previous and (
        previous["app"] != app or previous["sign_in"] != json.dumps(sign_in or {})
      ):
        self.end_host_links(previous["app"], host)
      if not previous or (
        previous["app"],
        previous["address"],
        previous["port"],
        previous["scheme"],
      ) != (app, address, port, scheme):
        self.invalidate(host)
      self.q(
        "INSERT OR REPLACE INTO routes"
        " (host, app, domain, address, port, scheme, made_by, name, sign_in, desc)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        host,
        app,
        domain,
        address,
        port,
        scheme,
        made_by,
        name,
        json.dumps(sign_in or {}),
        desc,
      )
      if first:
        self._set_access(app, host, Access())
        if admin is False and self.signs_in(host):
          self.put_grant(None, app, host, None, Scope.LAN, "pass", None)
    self.routes_version += 1

  def delete_route(self, host):
    self.routes_version += 1
    removed = None
    with self._tx():
      row = self.route(host)
      if not row:
        return None
      app = row["app"]
      self.end_host_links(app, host)
      self.q("DELETE FROM routes WHERE host = ?", host)
      if not self.one("SELECT 1 FROM routes WHERE app = ?", app):
        self.end_app_sign_ins(app)
        removed = app
    self._notify_ended()
    return removed

  def saved_access(self):
    return self._access.items()

  def route_settings(self, app, host) -> Access:
    return self._access.get((app, host), Access())

  def _set_access(self, app, host, access: Access):
    self.q(
      "INSERT INTO access (app, host, paused) VALUES (?, ?, ?)"
      " ON CONFLICT(app, host) DO UPDATE SET paused=excluded.paused",
      app,
      host,
      *access,
    )
    self._access[app, host] = access
    # Pause is compiled into the policy table with the grants.
    self.grants_version += 1

  def grants(self):
    """Each with the username of who it is for and whether they are active.
    Anyone's have neither, and come first."""
    return self.q(
      "SELECT g.*, d.username, d.active FROM grants g"
      " LEFT JOIN domain_accounts d ON d.id = g.account"
      " ORDER BY d.username, g.scope, g.id"
    )

  def grant(self, gid):
    return self.one("SELECT * FROM grants WHERE id = ?", gid)

  def grant_like(self, app, host, account, scope):
    return self.one(
      "SELECT id FROM grants WHERE app = ? AND host = ? AND account IS ?"
      " AND all_accounts = ? AND scope = ?",
      app,
      host,
      None if account == "all" else account,
      account == "all",
      scope,
    )

  def put_grant(self, gid, app, host, account, scope, level, app_account) -> int:
    """`gid` None adds one. Returns its id."""
    with self._tx():
      if gid is not None:
        self.delete_grant(gid)
      all_accounts = account == "all"
      saved_account = None if all_accounts else account
      cur = self._conn.execute(
        "INSERT INTO grants (id, app, host, account, scope, level, app_account, all_accounts)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (gid, app, host, saved_account, scope, level, app_account, all_accounts),
      )
      self._grant_changed(app, host, account)
    return cur.lastrowid

  def delete_grant(self, gid):
    with self._tx():
      row = self.grant(gid)
      if not row:
        return
      self.q("DELETE FROM grants WHERE id = ?", gid)
      account = "all" if row["all_accounts"] else row["account"]
      self._grant_changed(row["app"], row["host"], account)

  def _grant_changed(self, app, host, account):
    self.grants_version += 1
    if account == "all":
      self.end_host_links(app, host)
    elif account is None:
      self.invalidate(host, app)
    else:
      self.end_host_links(app, host, account)

  def set_paused(self, app, host, paused: bool):
    self._set_access(app, host, self.route_settings(app, host)._replace(paused=paused))
    self.invalidate(host, app)

  def end_app_sign_ins(self, app):
    with self._tx():
      self._end_app_links(app, "SELECT id FROM visitor_sessions")

  def forget_host(self, app, host):
    with self._tx():
      self.end_host_links(app, host)
      # Its grants go with it.
      self.q("DELETE FROM access WHERE app = ? AND host = ?", app, host)
      self._access.pop((app, host), None)
      self.grants_version += 1

  def forget_app(self, app):
    with self._tx():
      self.end_app_sign_ins(app)
      self.q("DELETE FROM access WHERE app = ?", app)
      self.grants_version += 1
      self.q("DELETE FROM app_sessions WHERE app = ?", app)
      for key in list(self._access):
        if key[0] == app:
          del self._access[key]

  def domain_accounts(self):
    return self.q(
      "SELECT d.id, d.username, d.name, d.email, d.active, d.created,"
      " (SELECT count(*) FROM grants g WHERE g.account = d.id) AS grants,"
      " (SELECT count(*) FROM visitor_sessions v"
      "  WHERE v.domain_account_id = d.id AND v.last_seen >= ?) AS browsers"
      " FROM domain_accounts d ORDER BY d.username",
      self._oldest_live(),
    )

  def domain_account(self, aid):
    return self.one(
      "SELECT id, username, name, email, active, created, hash = x'' AS no_password,"
      " totp IS NOT NULL AS enrolled"
      " FROM domain_accounts WHERE id = ?",
      aid,
    )

  def add_domain_account(self, username, name):
    """No one can sign in to it until a password is set."""
    if self.one("SELECT 1 FROM domain_accounts WHERE username = ?", username):
      raise ValueError(f"There is already a domain account named {username}.")
    cur = self._conn.execute(
      "INSERT INTO domain_accounts (username, name, salt, hash, created)"
      " VALUES (?, ?, ?, ?, ?)",
      (username, name, *NO_PASSWORD, time.time()),
    )
    self.grants_version += 1
    return cur.lastrowid

  def set_totp(self, aid, secret, step):
    self.q(
      "UPDATE domain_accounts SET totp = ?, totp_step = ? WHERE id = ?",
      self._cipher.encrypt(secret.encode()),
      step,
      aid,
    )

  def accept_code(self, account, code):
    if not account["totp"]:
      return False
    try:
      secret = self._cipher.decrypt(account["totp"]).decode()
    except InvalidToken:
      return False
    step = totp_step(secret, code)
    if step is None:
      return False
    return (
      self.one(
        "UPDATE domain_accounts SET totp_step = ? WHERE id = ? AND totp_step < ? RETURNING id",
        step,
        account["id"],
        step,
      )
      is not None
    )

  async def check_domain_account(self, username, password):
    row = self.one("SELECT * FROM domain_accounts WHERE username = ?", username)
    salt = row["salt"] if row else b"no such name 16b"
    hashed = await asyncio.to_thread(_scrypt, password, salt)
    if not row or not hmac.compare_digest(hashed, row["hash"]):
      return None
    # The password can change, or the account end, while the hash is worked out.
    return self.unchanged_domain_account(row)

  def unchanged_domain_account(self, row):
    return self.one(
      "SELECT * FROM domain_accounts WHERE id = ? AND hash = ? AND totp IS ? AND active = 1",
      row["id"],
      row["hash"],
      row["totp"],
    )

  def set_profile(self, aid, name, email):
    self.q(
      "UPDATE domain_accounts SET name = ?, email = ? WHERE id = ?", name, email, aid
    )

  def reset_password(self, aid) -> str:
    """Signs the account out, and nothing typed signs it in again until the link
    this returns is used."""
    with self._tx():
      self.end_domain_account_sessions(aid)
      self.q(
        "UPDATE domain_accounts SET salt = ?, hash = ?, totp = NULL, totp_step = NULL WHERE id = ?",
        *NO_PASSWORD,
        aid,
      )
      return self.new_password_link(aid)

  def new_password_link(self, aid) -> str:
    """Ends the account's earlier link."""
    token = secrets.token_urlsafe(32)
    self.q(
      "INSERT OR REPLACE INTO password_links (account, token_hash, expires)"
      " VALUES (?, ?, ?)",
      aid,
      digest(token),
      time.time() + PASSWORD_LINK_SECONDS,
    )
    return token

  def password_link_account(self, token):
    return self.one(
      "SELECT d.id, d.username FROM password_links l"
      " JOIN domain_accounts d ON d.id = l.account"
      " WHERE l.token_hash = ? AND l.expires > ? AND d.active = 1",
      digest(token),
      time.time(),
    )

  def password_link_expires(self, aid) -> float | None:
    row = self.one(
      "SELECT expires FROM password_links WHERE account = ? AND expires > ?",
      aid,
      time.time(),
    )
    return row and row["expires"]

  # `keep` is the session of a visitor changing their own password, `link` the
  # token of the link that sets it. False, with nothing changed, if either ended
  # meanwhile.
  async def set_password(self, aid, password, keep=None, link=None) -> bool:
    salt, hashed = await _hash(password)
    with self._tx():
      if keep and not self.one(
        "SELECT 1 FROM visitor_sessions WHERE cookie_hash = ?", keep["cookie_hash"]
      ):
        return False
      if link:
        found = self.password_link_account(link)
        if not found or found["id"] != aid:
          return False
      self.q("DELETE FROM password_links WHERE account = ?", aid)
      self.q(
        "UPDATE domain_accounts SET salt = ?, hash = ? WHERE id = ?", salt, hashed, aid
      )
      self.end_domain_account_sessions(aid, keep and keep["id"])
    return True

  def set_active(self, aid, active):
    with self._tx():
      self.q("UPDATE domain_accounts SET active = ? WHERE id = ?", int(active), aid)
      self.grants_version += 1
      if not active:
        self.end_domain_account_sessions(aid)

  def delete_domain_account(self, aid):
    with self._tx():
      self.end_domain_account_sessions(aid)
      self.q("DELETE FROM domain_accounts WHERE id = ?", aid)
      self.grants_version += 1

  def domain_account_sessions(self, aid):
    rows = self.q(
      SESSIONS + " WHERE v.domain_account_id = ? ORDER BY v.last_seen DESC", aid
    )
    return [row for row in rows if self._live(row)]

  def active_names(self):
    return {
      row["id"]: row["username"]
      for row in self.q("SELECT id, username FROM domain_accounts WHERE active")
    }

  def usernames(self):
    return self.q("SELECT id, username FROM domain_accounts")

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

  def end_host_links(self, app, host, account=None):
    where = "app = ? AND host = ?"
    args = (app, host)
    if account is not None:
      where += " AND visitor_session_id IN (SELECT id FROM visitor_sessions WHERE domain_account_id = ?)"
      args += (account,)
    with self._tx():
      self.q(f"DELETE FROM host_links WHERE {where}", *args)
      self.q(f"UPDATE app_sessions SET visitor_session_id = NULL WHERE {where}", *args)
    self.invalidate(host, app)
    self._notify_ended()

  def new_visitor_session(self, address, user_agent, domain_account_id: int):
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
      "SELECT h.visitor_session_id, h.expires, h.app_account, v.last_seen,"
      " v.domain_account_id"
      " FROM host_links h"
      " JOIN visitor_sessions v ON v.id = h.visitor_session_id"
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
    return AuthResult(
      row["domain_account_id"], row["visitor_session_id"], row["app_account"]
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
      for row in self.q(
        "SELECT DISTINCT host FROM host_links WHERE visitor_session_id IN"
        f" (SELECT id FROM visitor_sessions WHERE {where})",
        *args,
      ):
        self.invalidate(row["host"])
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
    return [row for row in rows if self._live(row)]

  def link_host(self, sid, app, host, expires=None, app_account=None):
    token = secrets.token_urlsafe(32)
    with self._tx():
      self.q(
        "DELETE FROM host_links WHERE visitor_session_id = ? AND app = ? AND host = ?",
        sid,
        app,
        host,
      )
      self.q(
        "INSERT INTO host_links (cookie_hash, visitor_session_id, app, host, expires, app_account)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        digest(token),
        sid,
        app,
        host,
        expires,
        app_account,
      )
    return token

  def unlink_host_for(self, sid, app, host):
    cur = self._conn.execute(
      "DELETE FROM host_links WHERE visitor_session_id = ? AND app = ? AND host = ?",
      (sid, app, host),
    )
    if cur.rowcount > 0:
      self.invalidate(host)
      self._notify_ended()

  def host_link(self, token):
    if not token:
      return None
    return self.one("SELECT * FROM host_links WHERE cookie_hash = ?", digest(token))

  def unlink_other_identity(self, sid, app, host, app_account):
    # A browser moving between networks may now sign in as someone else.
    old = self.one(
      "SELECT app_account FROM host_links WHERE visitor_session_id=? AND app=? AND host=?",
      sid,
      app,
      host,
    )
    if old and old["app_account"] != app_account:
      self.unlink_host_for(sid, app, host)
      self.detach_app_session(sid, app, host)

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
      self.invalidate(host)
      self._notify_ended()
      return True
    return False

  def unlinked_app_sessions(self):
    return self.q(UNLINKED)

  def unlinked_app_session(self, asid):
    return self.one(UNLINKED + " AND a.id = ?", asid)

  def bind_credentials(self, asid, values):
    with self._tx():
      for value in values:
        self.q(
          "INSERT INTO session_credentials VALUES (?, ?) ON CONFLICT DO NOTHING",
          digest(value),
          asid,
        )

  def credential_owners(self):
    return {
      r["digest"]: r["session_id"] for r in self.q("SELECT * FROM session_credentials")
    }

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

  def sources(self):
    return self.q("SELECT * FROM sources ORDER BY name")

  def add_source(self, name, peer, address_header):
    if self.one("SELECT 1 FROM sources WHERE name = ?", name):
      raise ValueError(f"There is already a source named {name}.")
    label = "k" + secrets.token_hex(16)
    self.q(
      "INSERT INTO sources VALUES (?, ?, ?, ?, ?)",
      name,
      label,
      peer,
      address_header,
      time.time(),
    )

  def delete_source(self, name):
    self.q("DELETE FROM sources WHERE name = ?", name)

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
    if not slide:
      return bool(
        self.one(
          "SELECT 1 FROM admin_sessions WHERE cookie_hash = ? AND last_seen >= ?",
          digest(token),
          now - ADMIN_SECONDS,
        )
      )
    self.q("DELETE FROM admin_sessions WHERE last_seen < ?", now - ADMIN_SECONDS)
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

  def add_sign_in_attempt(
    self,
    kind,
    address,
    app,
    name,
    outcome,
    *,
    t,
    http_status=None,
    host=None,
    app_account=None,
    reason=None,
    source=None,
  ):
    self.q(
      "INSERT INTO sign_in_attempts (t, kind, address, app, name, outcome, http_status,"
      " host, app_account, reason, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
      t,
      kind,
      address,
      app,
      name,
      outcome,
      http_status,
      host,
      app_account,
      reason,
      source,
    )

  def delete_app_refusal(self, name, app, host, app_account):
    self.q(
      "DELETE FROM sign_in_attempts WHERE kind = 'app_account' AND name = ?"
      " AND app = ? AND host = ? AND app_account = ?",
      name,
      app,
      host,
      app_account,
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

  def top_addresses(self, since, limit=10):
    return self.q(
      "SELECT address, sum(requests) AS requests, sum(errors) AS errors"
      " FROM traffic WHERE hour >= ? GROUP BY address"
      " ORDER BY requests DESC, address LIMIT ?",
      since,
      limit,
    )

  def recent_sign_ins(self, limit=20):
    return self.q(
      "SELECT * FROM sign_in_attempts ORDER BY t DESC, rowid DESC LIMIT ?", limit
    )


if __name__ == "__main__":
  migrate()
