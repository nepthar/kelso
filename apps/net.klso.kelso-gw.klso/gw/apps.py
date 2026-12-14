"""Rendered sign-in headers from kelsod stay in memory only, never written to
disk or logged.
"""

import asyncio
import http.client
import json
import re
import socket
import string
from dataclasses import dataclass, field
from enum import Enum
from urllib.parse import quote, unquote_to_bytes

import db

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# A kelso app id cannot hold a colon, so these never collide with one.
OWN = "route:"

# RFC 6265 token and cookie-octets: neither needs quoting or escaping.
COOKIE_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
COOKIE_VALUE = re.compile(r"[\x21\x23-\x2B\x2D-\x3A\x3C-\x5B\x5D-\x7E]*")
OUR_COOKIE_PREFIX = "__Host-kelso_gw"
# Lower bound stops a browser looping; upper is the longest its cookies last.
EXPIRES_IN = (60, 400 * 86400)
OPEN_PATH = re.compile(r"(/[a-z0-9._~-]+)+/?")
# Paths an app might resolve somewhere other than how they read.
UNCLEAR_PATH = re.compile(
  r"//|\\|;|(^|/)\.\.?(/|$)|%(?![0-9a-f]{2})|%(2e|2f|5c|25|3b|[01][0-9a-f]|7f)",
  re.IGNORECASE,
)
# An app decodes %XX of these as if plain.
UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
ENCODED = re.compile(r"%([0-9A-Fa-f]{2})")
ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


class PathKind(Enum):
  OPEN = "open"
  LOGIN = "login"
  SIGN_IN = "needs a sign-in"


def norm_host(host: str | None) -> str:
  return (host or "").split(":")[0].lower()


def origin(host: str) -> str:
  return f"https://{host}"


@dataclass(frozen=True)
class Check:
  path: str
  headers: tuple[str, ...] = ()
  query: tuple[str, ...] = ()


@dataclass
class SignIn:
  route: str = "main"
  level: str | None = None
  header_names: list[str] = field(default_factory=list)
  accounts: list[str] = field(default_factory=list)
  # No trailing /.
  open_paths: list[str] = field(default_factory=list)
  login_paths: list[str] = field(default_factory=list)
  check: Check | None = None

  @classmethod
  def stored(cls, route: str, kept: dict) -> "SignIn":
    check = kept.get("check")
    return cls(
      route=route,
      level=kept.get("level"),
      header_names=list(kept.get("header_names", [])),
      accounts=list(kept.get("accounts", [])),
      open_paths=[p.rstrip("/") for p in kept.get("open_paths", [])],
      login_paths=[p.rstrip("/") for p in kept.get("login_paths", [])],
      check=Check(
        check["path"], tuple(check.get("headers", [])), tuple(check.get("query", []))
      )
      if check
      else None,
    )

  @property
  def signs_in_as_account(self):
    return self.level in ("header", "session")

  @property
  def starts_app_sessions(self):
    return self.level == "session"

  @property
  def sends_headers(self):
    return self.level == "header"

  def path_kind(self, uri: str) -> PathKind:
    path = uri.split("?", 1)[0].translate(ASCII_LOWER)
    if _under(path, self.login_paths):
      return PathKind.LOGIN
    if _under(path, self.open_paths):
      return PathKind.OPEN
    return PathKind.SIGN_IN


@dataclass
class App:
  id: str
  routes: list[tuple[str, str]] = field(default_factory=list)
  # By host: each route's own [sign_in.<route>].
  sign_ins: dict[str, SignIn] = field(default_factory=dict)
  made_by: dict[str, str] = field(default_factory=dict)

  def _all(self, key: str) -> list[str]:
    return sorted({item for s in self.sign_ins.values() for item in getattr(s, key)})

  @property
  def signs_in_as_account(self):
    return any(s.signs_in_as_account for s in self.sign_ins.values())

  @property
  def accounts(self):
    return self._all("accounts")

  @property
  def open_paths(self):
    return self._all("open_paths")

  @property
  def login_paths(self):
    return self._all("login_paths")

  @property
  def makers(self):
    return ", ".join(sorted(set(self.made_by.values())))

  @property
  def name(self):
    return self.own_subdomain or self.id.rsplit(".", 1)[-1]

  @property
  def own_subdomain(self):
    return self.id[len(OWN) :] if self.id.startswith(OWN) else None

  @property
  def hosts(self):
    return [host for host, _ in self.routes]


def unclear(uri: str) -> bool:
  path = uri.split("?", 1)[0]
  return bool(
    UNCLEAR_PATH.search(path)
    or any(chr(int(code, 16)) in UNRESERVED for code in ENCODED.findall(path))
    or not _utf8(path)
  )


def _under(path: str, prefixes: list[str]) -> bool:
  return any(path == p or path.startswith(p + "/") for p in prefixes)


def _utf8(path: str) -> bool:
  try:
    unquote_to_bytes(path).decode("utf-8")
  except UnicodeDecodeError:
    return False
  return True


CHECK_PATH = re.compile(r"/[\x21-\x7e]*")
CHECK_NAME = re.compile(r"[A-Za-z0-9._-]+")


def check_ok(check) -> bool:
  if check is None:
    return True
  if not isinstance(check, dict) or set(check) - {"path", "headers", "query"}:
    return False
  path, headers, query = check.get("path"), check.get("headers"), check.get("query")
  names = (
    [*headers, *query]
    if isinstance(headers, list) and isinstance(query, list)
    else None
  )
  return (
    isinstance(path, str)
    and CHECK_PATH.fullmatch(path) is not None
    and "//" not in path
    and bool(names)
    and all(isinstance(n, str) and CHECK_NAME.fullmatch(n) for n in names)
    # A browser's Cookie header holds the gateway's own cookies.
    and not any(n.lower() in ("cookie", "host") for n in headers)
  )


def open_path_ok(path) -> bool:
  return (
    isinstance(path, str)
    and OPEN_PATH.fullmatch(path) is not None
    and not UNCLEAR_PATH.search(path)
  )


def app_name(app_id: str) -> str:
  return App(app_id).name


def _upstream(row) -> str:
  address = row["address"]
  address = "host.docker.internal" if address in LOOPBACK else address
  address = f"[{address}]" if ":" in address else address
  return f"{row['scheme']}://{address}:{row['port']}"


class RouteCache:
  def __init__(self, store: db.Store, domain: str):
    self._store = store
    self._domain = domain
    self._version = -1
    self._by_id: dict[str, App] = {}
    self._by_host: dict[str, App] = {}

  def _refresh(self) -> None:
    if self._version == self._store.routes_version:
      return
    by_id: dict[str, App] = {}
    by_host: dict[str, App] = {}
    for row in self._store.routes():
      if row["domain"] != self._domain:
        continue
      app_id = row["app"]
      app = by_id.get(app_id)
      if app is None:
        app = by_id[app_id] = App(id=app_id)
      host = f"{row['subdomain']}.{row['domain']}"
      app.routes.append((host, _upstream(row)))
      app.sign_ins[host] = SignIn.stored(row["name"], json.loads(row["sign_in"]))
      app.made_by[host] = row["made_by"]
      by_host[host] = app
    self._by_id = by_id
    self._by_host = by_host
    self._version = self._store.routes_version

  def loaded(self) -> dict[str, App]:
    self._refresh()
    return self._by_id

  def by_host(self, host: str) -> App | None:
    self._refresh()
    return self._by_host.get(norm_host(host))

  def app_key(self, app_id: str, token: str) -> str:
    return (
      app_id
      if self._store.token_address(token) == db.THIS_HOST
      else f"{app_id}@{token}"
    )


class Refused(RuntimeError): ...


class _UnixConnection(http.client.HTTPConnection):
  def __init__(self, path, timeout):
    super().__init__("localhost", timeout=timeout)
    self._unix_path = path

  def connect(self):
    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    self.sock.settimeout(self.timeout)
    self.sock.connect(self._unix_path)


def app_icon(socket_path: str, app_id: str) -> tuple[str, bytes] | None:
  if not socket_path:
    return None
  # Just over kelsod's own timeout for one app.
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
    self.sign_in_cache: dict[tuple[str, str, str], dict] = {}
    self._fills: dict[tuple[str, str, str], asyncio.Task] = {}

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
    if address:
      user, _, host = address.rpartition("@")
      request = request | {"host": host} | ({"user": user} if user else {})
    try:
      # Longer than kelsod's own sign-in and ssh timeouts, so its reason arrives.
      return self._call("POST", "/sign-in", request, timeout=35 if address else 20)
    except (OSError, ValueError, KeyError) as e:
      raise RuntimeError(f"kelsod at {self._api or self._socket}: {e}") from e

  def _where(self, app_id: str) -> tuple[str, str]:
    name, _, token = app_id.partition("@")
    address = self._store.token_address(token) if token else ""
    if token and not address:
      raise RuntimeError(
        f"The token {token} was deleted, so {name}'s host is not known"
      )
    return name, address

  def cached_sign_in(self, app_id: str, route: str, account: str) -> dict | None:
    return self.sign_in_cache.get((app_id, route, account))

  def clear_cache(self, app_id: str) -> None:
    for key in [k for k in self.sign_in_cache if k[0] == app_id]:
      del self.sign_in_cache[key]
    for key in [k for k in self._fills if k[0] == app_id]:
      del self._fills[key]

  async def host_apps(self, address: str) -> list[str]:
    answered = await asyncio.to_thread(self._ask, {"do": "apps"}, address)
    return answered["apps"]

  async def start_sign_in(
    self,
    app_id: str,
    route: str,
    account: str,
    *,
    origin: str = "",
    session_id: str = "",
  ) -> dict:
    key = (app_id, route, account)
    if not origin:
      if kept := self.sign_in_cache.get(key):
        return kept
      fill = self._fills.get(key)
      if fill is None:
        fill = asyncio.ensure_future(
          self._start_uncached(key, origin="", session_id="")
        )
        self._fills[key] = fill
        fill.add_done_callback(lambda done: self._filled(key, done))
      # Shielded: one waiter cancelling must not fail the others.
      return await asyncio.shield(fill)
    return await self._start_uncached(key, origin=origin, session_id=session_id)

  def _filled(self, key, fill: asyncio.Task) -> None:
    if self._fills.get(key) is fill:
      del self._fills[key]
    # Else asyncio reports a failure every waiter gave up on as unhandled.
    if not fill.cancelled():
      fill.exception()

  async def _start_uncached(self, key, *, origin: str, session_id: str) -> dict:
    app_id, route, account = key
    name, address = self._where(app_id)
    if session_id:
      accepts = ["cookies", "local_storage"]
    elif origin:
      accepts = ["headers", "cookies", "local_storage"]
    else:
      accepts = ["headers"]
    request = {
      "do": "start",
      "app": name,
      "route": route,
      "account": account,
      "accepts": accepts,
    }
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

  async def end_sign_in(self, app_id: str, route: str, session_id: str) -> None:
    name, address = self._where(app_id)
    request = {"do": "end", "app": name, "route": route, "session_id": session_id}
    await asyncio.to_thread(self._ask, request, address)
