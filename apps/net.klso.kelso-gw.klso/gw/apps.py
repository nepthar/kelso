"""Routed apps, host lookup cache, kelsod sign-in calls, and app icons.

Routes and app sign-in metadata live in SQLite (`Store`). Rendered sign-in
headers from kelsod stay in memory only, never written to disk or logged.
"""

import asyncio
import http.client
import json
import re
import socket
from dataclasses import dataclass, field
from urllib.parse import quote, unquote_to_bytes

import db

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# A route added on the admin page is its own app, "route:<subdomain>". A kelso
# app id cannot hold a colon.
OWN = "route:"

# What a result may give a browser. A cookie's name is an RFC 6265 token and
# its value that RFC's cookie-octets, so neither needs quoting or escaping.
COOKIE_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
COOKIE_VALUE = re.compile(r"[\x21\x23-\x2B\x2D-\x3A\x3C-\x5B\x5D-\x7E]*")
OUR_COOKIE_PREFIX = "__Host-kelso_gw"
# A result is started again no sooner than this, or a browser would loop, and
# no later than its cookies last.
EXPIRES_IN = (60, 400 * 86400)
# An open path as a bundle may write it: segments of plain characters.
OPEN_PATH = re.compile(r"(/[A-Za-z0-9._~!$&'()+,=:@-]+)+/?")
# A request path an app might resolve to somewhere other than how it reads:
# //, \, ;, a dot segment, or an encoded dot, slash, backslash, percent,
# semicolon or control character.
UNCLEAR_PATH = re.compile(
  r"//|\\|;|(^|/)\.\.?(/|$)|%(2e|2f|5c|25|3b|[01][0-9a-f]|7f)",
  re.IGNORECASE,
)


def norm_host(host: str | None) -> str:
  return (host or "").split(":")[0].lower()


def origin(host: str) -> str:
  return f"https://{host}"


@dataclass
class App:
  id: str
  routes: list[tuple[str, str]] = field(default_factory=list)
  level: str | None = None
  header_names: list[str] = field(default_factory=list)
  accounts: list[str] = field(default_factory=list)
  # Path prefixes passed to the app without sign-in, without a trailing /.
  open_paths: list[str] = field(default_factory=list)
  # host -> who made its route: "kelso", "admin", or a token's name.
  made_by: dict[str, str] = field(default_factory=dict)

  @property
  def signs_in_as_account(self):
    """Whether the gateway can sign a visitor in to this app as one of its app accounts."""
    return self.level in ("header", "session")

  @property
  def starts_app_sessions(self):
    """Whether signing a visitor in starts an app session for that visitor alone."""
    return self.level == "session"

  @property
  def sends_headers(self):
    """Whether the gateway signs a visitor in with headers on every request."""
    return self.level == "header"

  def leaves_open(self, uri: str) -> bool:
    """Whether a request for `uri`, a path and query, is under one of `open_paths`."""
    path = uri.split("?", 1)[0]
    if UNCLEAR_PATH.search(path) or not _utf8(path):
      return False
    return any(path == p or path.startswith(p + "/") for p in self.open_paths)

  @property
  def makers(self):
    return ", ".join(sorted(set(self.made_by.values())))

  @property
  def name(self):
    return self.own_subdomain or self.id.rsplit(".", 1)[-1]

  @property
  def own_subdomain(self):
    """The subdomain of a route added on the admin page, or None for a kelso app."""
    return self.id[len(OWN) :] if self.id.startswith(OWN) else None

  @property
  def hosts(self):
    return [host for host, _ in self.routes]


def _utf8(path: str) -> bool:
  """Whether `path` decodes to strict UTF-8, which refuses overlong forms such as %c0%ae."""
  try:
    unquote_to_bytes(path).decode("utf-8")
  except UnicodeDecodeError:
    return False
  return True


def open_path_ok(path) -> bool:
  """Whether `path` is an open path a route may hold: not / alone, no dot segments."""
  return (
    isinstance(path, str)
    and OPEN_PATH.fullmatch(path) is not None
    and not UNCLEAR_PATH.search(path)
  )


def app_name(app_id: str) -> str:
  """What the admin and sign-in pages call an app, routed or not."""
  return App(app_id).name


def _upstream(row) -> str:
  address = row["address"]
  address = "host.docker.internal" if address in LOOPBACK else address
  address = f"[{address}]" if ":" in address else address
  return f"{row['scheme']}://{address}:{row['port']}"


class RouteCache:
  """Versioned in-memory view of routed apps, indexed by app id and by host."""

  def __init__(self, store: db.Store, domain: str):
    self._store = store
    self._domain = domain
    self._version = -1
    self._by_id: dict[str, App] = {}
    self._by_host: dict[str, App] = {}

  def _refresh(self) -> None:
    if self._version == self._store.routes_version:
      return
    meta = self._store.apps_meta()
    by_id: dict[str, App] = {}
    by_host: dict[str, App] = {}
    for row in self._store.routes():
      if row["domain"] != self._domain:
        continue
      app_id = row["app"]
      app = by_id.get(app_id)
      if app is None:
        info = meta.get(app_id, {})
        app = App(
          id=app_id,
          level=info.get("level"),
          header_names=list(info.get("header_names", [])),
          accounts=list(info.get("accounts", [])),
          open_paths=[p.rstrip("/") for p in info.get("open_paths", [])],
        )
        by_id[app_id] = app
      host = f"{row['subdomain']}.{row['domain']}"
      app.routes.append((host, _upstream(row)))
      app.made_by[host] = row["made_by"]
      by_host[host] = app
    self._by_id = by_id
    self._by_host = by_host
    self._version = self._store.routes_version

  def loaded(self) -> dict[str, App]:
    """Every app with a route on this gateway's domain. Do not mutate the result."""
    self._refresh()
    return self._by_id

  def by_host(self, host: str) -> App | None:
    """The routed app for `host`, in O(1), or None."""
    self._refresh()
    return self._by_host.get(norm_host(host))

  def app_key(self, app_id: str, token: str) -> str:
    """What this gateway calls a token's app: its id, with "@<token>" on another host."""
    return (
      app_id
      if self._store.token_address(token) == db.THIS_HOST
      else f"{app_id}@{token}"
    )


class Refused(RuntimeError):
  """The app's host will not sign this visitor in; asking again will not change it."""


class _UnixConnection(http.client.HTTPConnection):
  def __init__(self, path, timeout):
    super().__init__("localhost", timeout=timeout)
    self._unix_path = path

  def connect(self):
    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    self.sock.settimeout(self.timeout)
    self.sock.connect(self._unix_path)


def app_icon(socket_path: str, app_id: str) -> tuple[str, bytes] | None:
  """(type, body) of the icon kelsod's app API has for an app on this host, or None."""
  if not socket_path:
    return None
  # Just over the time kelsod gives one look at an app.
  conn = _UnixConnection(socket_path, timeout=7)
  try:
    conn.request("GET", f"/apps/{quote(app_id, safe='')}/icon")
    response = conn.getresponse()
    body = response.read()
  except (OSError, http.client.HTTPException):
    return None
  finally:
    conn.close()
  kind = response.headers.get_content_type()
  return (kind, body) if response.status == 200 and kind.startswith("image/") else None


def _checked(result: dict, accepts: list[str]) -> dict:
  """A result the gateway can give a browser as it is. Raises RuntimeError."""
  for part in ("headers", "cookies", "local_storage"):
    held = result.get(part, {})
    if not isinstance(held, dict) or not all(
      isinstance(k, str) and isinstance(v, str) for k, v in held.items()
    ):
      raise RuntimeError(f"its {part} is not names and text values")
    if held and part not in accepts:
      raise RuntimeError(f"it gave {part}, which this sign-in does not accept")
  for name, value in result.get("cookies", {}).items():
    if not COOKIE_NAME.fullmatch(name) or name.lower().startswith(
      OUR_COOKIE_PREFIX.lower()
    ):
      raise RuntimeError(f"it cannot set a cookie named {name!r}")
    if not COOKIE_VALUE.fullmatch(value):
      raise RuntimeError(f"the cookie {name} has a value no browser would keep")
  if result.get("session") and result.get("headers"):
    raise RuntimeError("headers for an app session are not supported yet")
  if "entry_path" in result and result["entry_path"] is not None:
    path = result["entry_path"]
    if not isinstance(path, str):
      raise RuntimeError("its entry_path is not a path")
    if path and (
      not path.startswith("/") or path.startswith("//") or "\r" in path or "\n" in path
    ):
      raise RuntimeError("its entry_path is not a path")
  if "expires_in" in result:
    seconds = result["expires_in"]
    if not isinstance(seconds, int) or isinstance(seconds, bool):
      raise RuntimeError("its expires_in is not a number of seconds")
    low, high = EXPIRES_IN
    result["expires_in"] = max(low, min(seconds, high))
  return result


class Kelsod:
  """Client for kelsod's sign-in API, with in-memory cache for non-session results."""

  def __init__(
    self,
    store: db.Store,
    *,
    socket_path: str = "",
    api_url: str = "",
    transport=None,
  ):
    self._store = store
    self._socket = socket_path
    self._api = api_url.strip()
    self._transport = transport
    self.sign_in_cache: dict[tuple[str, str], dict] = {}
    # The one ask under way for a result to cache, which every waiter shares.
    self._fills: dict[tuple[str, str], asyncio.Task] = {}

  def _call(self, method: str, path: str, payload=None, timeout: int = 5) -> dict:
    if self._transport is not None:
      return self._transport(method, path, payload, timeout)
    if self._api:
      host, _, port = self._api.split("://", 1)[-1].rstrip("/").rpartition(":")
      conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    else:
      conn = _UnixConnection(self._socket, timeout=timeout)
    body_bytes = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if body_bytes is not None else {}
    try:
      conn.request(method, path, body=body_bytes, headers=headers)
      response = conn.getresponse()
      body = json.loads(response.read())
    finally:
      conn.close()
    if response.status >= 400:
      raise RuntimeError(body.get("error", f"kelsod answered {response.status}"))
    return body

  def _ask(self, request: dict, address: str = "") -> dict:
    """kelsod's answer to a sign-in request, for this host or "host" / "user@host"."""
    if address:
      user, _, host = address.rpartition("@")
      request = request | {"host": host} | ({"user": user} if user else {})
    try:
      # Longer than kelsod waits on a sign-in command, and on ssh before that, so
      # its reason arrives and not our timeout.
      return self._call("POST", "/sign-in", request, timeout=35 if address else 20)
    except (OSError, ValueError, KeyError) as e:
      raise RuntimeError(f"kelsod at {self._api or self._socket}: {e}") from e

  def _where(self, app_id: str) -> tuple[str, str]:
    """The app id its host knows, and the host's address ("" for this host)."""
    name, _, token = app_id.partition("@")
    address = self._store.token_address(token) if token else ""
    if token and not address:
      raise RuntimeError(
        f"The token {token} was deleted, so {name}'s host is not known"
      )
    return name, address

  def cached_sign_in(self, app_id: str, account: str) -> dict | None:
    """Sync fast-path for cached header sign-ins on the hot path."""
    return self.sign_in_cache.get((app_id, account))

  def clear_cache(self, app_id: str) -> None:
    for key in [k for k in self.sign_in_cache if k[0] == app_id]:
      del self.sign_in_cache[key]
    for key in [k for k in self._fills if k[0] == app_id]:
      del self._fills[key]

  async def host_apps(self, address: str) -> list[str]:
    """The apps a far kelso host can be asked about. Raises RuntimeError."""
    answered = await asyncio.to_thread(self._ask, {"do": "apps"}, address)
    return answered["apps"]

  async def start_sign_in(
    self, app_id: str, account: str, *, origin: str = "", session_id: str = ""
  ) -> dict:
    """The result that signs a visitor in, asked of the app's host.

    With `origin` a browser is being linked to that host: the host is asked
    afresh, and may answer with cookies and storage for the browser, for the app
    session `session_id` if the app starts those. Without it, a cached result
    will do. One for a visitor alone is never kept. Raises Refused or RuntimeError.
    """
    key = (app_id, account)
    if not origin:
      if kept := self.sign_in_cache.get(key):
        return kept
      fill = self._fills.get(key)
      if fill is None:
        fill = asyncio.ensure_future(
          self._start_uncached(key, app_id, account, origin="", session_id="")
        )
        self._fills[key] = fill
        fill.add_done_callback(lambda done: self._filled(key, done))
      # Shielded: one waiter's browser going away does not fail the others.
      return await asyncio.shield(fill)
    return await self._start_uncached(
      key, app_id, account, origin=origin, session_id=session_id
    )

  def _filled(self, key, fill: asyncio.Task) -> None:
    if self._fills.get(key) is fill:
      del self._fills[key]
    # Read, so a failure every waiter gave up on is not reported as unhandled.
    if not fill.cancelled():
      fill.exception()

  async def _start_uncached(
    self, key, app_id: str, account: str, *, origin: str, session_id: str
  ) -> dict:
    name, address = self._where(app_id)
    if session_id:
      accepts = ["cookies", "local_storage"]
    elif origin:
      accepts = ["headers", "cookies", "local_storage"]
    else:
      accepts = ["headers"]
    request = {"do": "start", "app": name, "account": account, "accepts": accepts}
    if origin:
      request["origin"] = origin
    if session_id:
      request["session_id"] = session_id
    result = await asyncio.to_thread(self._ask, request, address)
    if "refused" in result:
      raise Refused(result["refused"])
    _checked(result, accepts).setdefault("headers", {})
    if not result.get("session"):
      self.sign_in_cache[key] = result
    return result

  async def end_sign_in(self, app_id: str, session_id: str) -> None:
    """Ends an app session the gateway started. Raises RuntimeError."""
    name, address = self._where(app_id)
    request = {"do": "end", "app": name, "session_id": session_id}
    await asyncio.to_thread(self._ask, request, address)
