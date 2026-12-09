"""App-session lifecycle: linking browsers, localStorage handoffs, and ending sessions.

All concurrency primitives for app sessions (per-app locks, sweep wakeup event,
and one-time handoff payloads) live here so no caller manages locks directly.
"""

import asyncio
import logging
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
  # The visitor's sign-in ended or changed while the app's host answered.
  SIGN_IN_AGAIN = "sign in again"


class LinkResult(NamedTuple):
  """Outcome of linking a browser to an app host."""

  kind: Link
  landing: str = ""
  token: str = ""
  cookies: dict[str, str] | None = None
  detail: str = ""


def _account(app: apps.App, mapping) -> str | None:
  """The app account a mapping signs a visitor in as, when the gateway can do that."""
  return mapping["account"] if app.signs_in_as_account else None


def _landing(entry_path: str | None, ret: str) -> str:
  """Where a just-linked browser goes: the app's entry path, if it has one, then `ret`."""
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
  """Owns per-app session locks, handoff payloads, and the background sweeper."""

  def __init__(self, store: db.Store, kelsod: apps.Kelsod):
    self._store = store
    self._kelsod = kelsod
    self._locks: dict[str, asyncio.Lock] = {}
    self._ended = asyncio.Event()
    self._end_failed: set[str] = set()
    # Browser storage a just-linked browser is to be given, by (visitor session, app, host).
    self._handoffs: dict[tuple, dict] = {}

  def _lock(self, app_id: str) -> asyncio.Lock:
    return self._locks.setdefault(app_id, asyncio.Lock())

  def wake(self) -> None:
    """Signals the sweeper to run before its periodic interval is up."""
    self._ended.set()

  async def link(
    self, app: apps.App, host: str, sid: int, mapping, ret: str
  ) -> LinkResult:
    """Links a browser to an app's host, starting its app sign-in under the app lock."""
    account = _account(app, mapping)
    async with self._lock(app.id):
      return await self._link_locked(app, host, sid, account, ret)

  async def _link_locked(
    self, app: apps.App, host: str, sid: int, account: str | None, ret: str
  ) -> LinkResult:
    started: dict = {}
    asid = ""
    existed = bool(self._store.app_session(sid, app.id, host))
    try:
      if account:
        # Asked each time a browser is linked so a changed sign-in is picked up;
        # the same id each time so an existing app session is replaced.
        asid = (
          self._store.make_app_session(sid, app.id, host)
          if app.starts_app_sessions
          else ""
        )
        started = await self._kelsod.start_sign_in(
          app.id, account, origin=apps.origin(host), session_id=asid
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
    # The visitor's sign-in can end or change while the app's host answers. What
    # was started is then not given to the browser, and the sweep ends it.
    session = self._store.visitor_session_by_id(sid)
    current = session and self._store.sign_in_for(session, app.id)
    if not current or _account(app, current) != account:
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
      self._handoffs[(sid, app.id, host)] = {
        "storage": storage,
        "landing": landing,
        "expires": now + HANDOFF_SECONDS,
      }
      landing = f"{apps.origin(host)}/.kelso/handoff"
    return LinkResult(
      Link.OK, landing=landing, token=token, cookies=started.get("cookies", {})
    )

  def take_handoff(self, sid: int, app_id: str, host: str) -> dict | None:
    """Returns and removes a pending localStorage handoff if live, else None."""
    entry = self._handoffs.pop((sid, app_id, host), None)
    if not entry or entry["expires"] < time.time():
      return None
    return {"storage": entry["storage"], "landing": entry["landing"]}

  async def _sweep_app(self, app_id: str, rows: list) -> None:
    for row in rows:
      asid = row["id"]
      async with self._lock(app_id):
        if not self._store.unlinked_app_session(asid):
          continue
        # Asked of the app's host even with its routes gone: the app session is
        # still there. One nobody can end goes when the admin removes the app here.
        try:
          await self._kelsod.end_sign_in(app_id, asid)
        except RuntimeError as e:
          # Tried again every pass, said once.
          if asid not in self._end_failed:
            log.warning("Could not end an app session of %s yet: %s", app_id, e)
          self._end_failed.add(asid)
          break
        self._end_failed.discard(asid)
        self._store.delete_app_session(asid)

  async def sweep(self) -> None:
    """Ends every app session whose browser is no longer linked to its host."""
    self._store.end_dead_visitor_sessions()
    rows = self._store.unlinked_app_sessions()
    live_ids = {row["id"] for row in rows}
    self._end_failed &= live_ids
    by_app: dict[str, list] = {}
    for row in rows:
      by_app.setdefault(row["app"], []).append(row)
    if by_app:
      await asyncio.gather(
        *(self._sweep_app(app_id, app_rows) for app_id, app_rows in by_app.items())
      )

  async def run(self) -> None:
    """Background loop sweeping unlinked app sessions on wakeup or every minute."""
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
