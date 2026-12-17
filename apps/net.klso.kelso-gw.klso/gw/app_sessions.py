"""All locking for app sessions (per-app locks, the sweep's wakeup, one-time
handoffs) lives here; no caller manages locks directly.
"""

import asyncio
import hmac
import logging
import math
import string
import time
from enum import Enum
from typing import NamedTuple
from urllib.parse import quote, urlsplit

import db

import apps

log = logging.getLogger("kelso.gw")
HANDOFF_SECONDS = 60
SWEEP_SECONDS = 60


class Link(Enum):
  OK = "ok"
  REFUSED = "refused"
  ERROR = "error"
  # The sign-in ended or changed while the app's host answered.
  SIGN_IN_AGAIN = "sign in again"


class LinkResult(NamedTuple):
  kind: Link
  landing: str = ""
  token: str = ""
  cookies: dict[str, str] | None = None
  detail: str = ""


def _app_account(sign_in: apps.SignIn, grant) -> str | None:
  return grant["app_account"] if sign_in.signs_in_as_account else None


def _landing(entry_path: str | None, ret: str) -> str:
  if not entry_path:
    return ret
  parts = urlsplit(ret)
  path = parts.path or "/"
  if path == urlsplit(entry_path).path:
    return ret
  asked = quote(f"{path}?{parts.query}" if parts.query else path, safe="")
  entry = string.Template(entry_path).substitute(return_path=asked)
  return f"{parts.scheme}://{parts.netloc.lower()}{entry}"


class AppSessions:
  def __init__(self, store: db.Store, kelsod: apps.Kelsod):
    self._store = store
    self._kelsod = kelsod
    self._locks: dict[str, asyncio.Lock] = {}
    self._ended = asyncio.Event()
    # When each last failed to end.
    self._end_failed: dict[str, float] = {}
    self._handoffs: dict[str, dict] = {}

  def _lock(self, app_id: str) -> asyncio.Lock:
    return self._locks.setdefault(app_id, asyncio.Lock())

  def wake(self) -> None:
    self._ended.set()

  async def link(
    self, app: apps.App, host: str, sid: int, cookie_hash: str, grant, ret: str
  ) -> LinkResult:
    app_account = _app_account(app.routes[host].sign_in, grant)
    async with self._lock(app.id):
      return await self._link_locked(app, host, sid, cookie_hash, app_account, ret)

  async def _link_locked(
    self,
    app: apps.App,
    host: str,
    sid: int,
    cookie_hash: str,
    app_account: str | None,
    ret: str,
  ) -> LinkResult:
    route = app.routes[host]
    sign_in = route.sign_in
    started: dict = {}
    asid = ""
    existed = bool(self._store.app_session(sid, app.id, host))
    try:
      if app_account:
        # Asked on every link so a changed sign-in is picked up; the same id
        # replaces an existing app session.
        asid = (
          self._store.make_app_session(sid, app.id, host, route.name)
          if sign_in.starts_app_sessions
          else ""
        )
        started = await self._kelsod.start_sign_in(
          app.id, route.name, app_account, origin=apps.origin(host), app_session_id=asid
        )
      landing = _landing(started.get("entry_path"), ret)
    except apps.Refused as e:
      log.info("%s refused a visitor: %s", app.id, e)
      if not existed and asid:
        self._store.delete_app_session(asid)
      self._store.unlink_host_for(sid, app.id, host)
      if existed:
        self.wake()
      return LinkResult(Link.REFUSED, detail=str(e))
    except (RuntimeError, KeyError, ValueError) as e:
      log.error("Could not sign a visitor in to %s: %s", app.id, e)
      return LinkResult(Link.ERROR, detail=str(e))
    # The sign-in can end or change while the host answers; then the sweep ends
    # what was started.
    session = self._store.visitor_session_by_id(sid)
    if session and not hmac.compare_digest(session["cookie_hash"], cookie_hash):
      session = None
    current = session and self._store.grant_for(session, app.id)
    detached = asid and self._store.app_session(sid, app.id, host) != asid
    if (
      not current
      or _app_account(sign_in, current) != app_account
      or detached
      or not self._store.access(app.id, host).auth
    ):
      return LinkResult(Link.SIGN_IN_AGAIN)
    # An app session this link does not carry on is the sweep's to end.
    if not started.get("session"):
      if not existed and asid:
        self._store.delete_app_session(asid)
      else:
        self._store.detach_app_session(sid, app.id, host)
    expires_in = started.get("expires_in")
    token = self._store.link_host(
      sid, app.id, host, expires_in and time.time() + expires_in
    )
    if storage := started.get("local_storage"):
      now = time.time()
      for key in [k for k, e in self._handoffs.items() if e["expires"] < now]:
        del self._handoffs[key]
      self._handoffs[db.digest(token)] = {
        "storage": storage,
        "landing": landing,
        "expires": now + HANDOFF_SECONDS,
      }
      landing = f"{apps.origin(host)}/.kelso/handoff"
    return LinkResult(
      Link.OK, landing=landing, token=token, cookies=started.get("cookies", {})
    )

  def take_handoff(self, link_hash: str) -> dict | None:
    entry = self._handoffs.pop(link_hash, None)
    if not entry or entry["expires"] < time.time():
      return None
    return {"storage": entry["storage"], "landing": entry["landing"]}

  async def _sweep_app(self, app_id: str, rows: list) -> None:
    # Stopping at a failure spares an app that is down. The latest to fail
    # goes last, so one that never ends cannot keep the others from their turn.
    for row in sorted(rows, key=lambda row: self._end_failed.get(row["id"], -math.inf)):
      asid = row["id"]
      async with self._lock(app_id):
        if not self._store.unlinked_app_session(asid):
          continue
        # Asked even with the app's routes gone: the app session still exists.
        try:
          await self._kelsod.end_sign_in(app_id, row["route"], asid)
        except RuntimeError as e:
          if asid not in self._end_failed:
            log.warning("Could not end an app session of %s yet: %s", app_id, e)
          self._end_failed[asid] = time.monotonic()
          break
        self._end_failed.pop(asid, None)
        self._store.delete_app_session(asid)

  async def sweep(self) -> None:
    self._store.end_dead_visitor_sessions()
    rows = self._store.unlinked_app_sessions()
    live_ids = {row["id"] for row in rows}
    self._end_failed = {k: t for k, t in self._end_failed.items() if k in live_ids}
    by_app: dict[str, list] = {}
    for row in rows:
      by_app.setdefault(row["app"], []).append(row)
    if by_app:
      await asyncio.gather(
        *(self._sweep_app(app_id, app_rows) for app_id, app_rows in by_app.items())
      )

  async def run(self) -> None:
    while True:
      self._ended.clear()
      try:
        await self.sweep()
      except Exception:
        log.exception("Could not end app sessions")
      try:
        await asyncio.wait_for(self._ended.wait(), SWEEP_SECONDS)
      except TimeoutError:
        pass
