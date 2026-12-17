"""Rendered sign-in headers from kelsod stay in memory only, never written to
disk or logged.
"""

import asyncio
import http.client
import ipaddress
import json
import re
import socket
import string
from dataclasses import dataclass, field
from enum import Enum
from urllib.parse import quote, unquote_to_bytes

import db
from shared import Shared

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
HOST_NAME = re.compile(r"[A-Za-z0-9_]([A-Za-z0-9._-]{0,252})")
# A kelso app id cannot hold a colon, so these never collide with one.
OWN = "route:"

# RFC 6265 token and cookie-octets: neither needs quoting or escaping.
COOKIE_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
COOKIE_VALUE = re.compile(r"[\x21\x23-\x2B\x2D-\x3A\x3C-\x5B\x5D-\x7E]*")
OUR_COOKIE_PREFIX = "__Host-kelso_gw"
# Lower bound stops a browser looping; upper is the longest its cookies last.
EXPIRES_IN = (60, 400 * 86400)
# Paths an app might resolve somewhere other than how they read.
UNCLEAR_PATH = re.compile(
  r"[\x00-\x1f\x7f]|//|\\|;|#|(^|/)\.\.?(/|$)|%(?![0-9a-f]{2})|%(2e|2f|5c|25|3b|[01][0-9a-f]|7f)",
  re.IGNORECASE,
)
# An app decodes %XX of these as if plain.
UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
OPEN_PATH_CHARS = frozenset(string.ascii_lowercase + string.digits + "-._~")
ENCODED = re.compile(r"%([0-9A-Fa-f]{2})")
ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


class PathKind(Enum):
  OPEN = "open"
  LOGIN = "login"
  SIGN_IN = "needs a sign-in"


def norm_host(host: str | None) -> str:
  return (host or "").split(":")[0].lower().removesuffix(".")


def origin(host: str) -> str:
  return f"https://{host}"


@dataclass(frozen=True, slots=True)
class Check:
  path: str
  headers: tuple[str, ...] = ()
  query: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SignIn:
  kind: str | None = None
  header_names: tuple[str, ...] = ()
  accounts: tuple[str, ...] = ()
  # No trailing /.
  open_paths: tuple[str, ...] = ()
  login_paths: tuple[str, ...] = ()
  check: Check | None = None

  @classmethod
  def stored(cls, kept: dict) -> "SignIn":
    check = kept.get("check")
    return cls(
      kind=kept.get("kind"),
      header_names=tuple(kept.get("header_names", ())),
      accounts=tuple(kept.get("accounts", ())),
      open_paths=tuple(p.rstrip("/") for p in kept.get("open_paths", ())),
      login_paths=tuple(p.rstrip("/") for p in kept.get("login_paths", ())),
      check=Check(check["path"], tuple(check["headers"]), tuple(check["query"]))
      if check
      else None,
    )

  @property
  def signs_in_as_account(self):
    return self.kind in ("header", "session")

  @property
  def starts_app_sessions(self):
    return self.kind == "session"

  @property
  def sends_headers(self):
    return self.kind == "header"

  def takes(self, app_account: str | None) -> bool:
    if not app_account or not self.signs_in_as_account or not self.accounts:
      return True
    return app_account in self.accounts

  def path_kind(self, uri: str) -> PathKind:
    path = uri.split("?", 1)[0].translate(ASCII_LOWER).split("/")
    if _under(path, self.login_paths):
      return PathKind.LOGIN
    if _under(path, self.open_paths):
      return PathKind.OPEN
    return PathKind.SIGN_IN


@dataclass(frozen=True, slots=True)
class Route:
  host: str
  # Its name in the app's manifest.
  name: str
  desc: str
  upstream: str
  made_by: str
  sign_in: SignIn


@dataclass(slots=True)
class App:
  id: str
  # By host.
  routes: dict[str, Route] = field(default_factory=dict)

  def _all(self, key: str) -> list[str]:
    return sorted({x for r in self.routes.values() for x in getattr(r.sign_in, key)})

  @property
  def signs_in_as_account(self):
    return any(r.sign_in.signs_in_as_account for r in self.routes.values())

  @property
  def sends_headers(self):
    return any(r.sign_in.sends_headers for r in self.routes.values())

  # Empty when any route takes every account.
  @property
  def accounts(self):
    signed_in = [r.sign_in for r in self.routes.values()]
    listed = [s.accounts for s in signed_in if s.signs_in_as_account]
    return sorted(set().union(*listed)) if all(listed) else []

  @property
  def open_paths(self):
    return self._all("open_paths")

  @property
  def login_paths(self):
    return self._all("login_paths")

  @property
  def check_paths(self):
    checks = (r.sign_in.check for r in self.routes.values())
    return sorted({check.path for check in checks if check})

  @property
  def makers(self):
    return ", ".join(sorted({r.made_by for r in self.routes.values()}))

  @property
  def name(self):
    return app_name(self.id)

  @property
  def own_subdomain(self):
    return self.id[len(OWN) :] if self.id.startswith(OWN) else None

  @property
  def hosts(self):
    return list(self.routes)


def unclear(uri: str) -> bool:
  path = uri.split("?", 1)[0]
  return bool(
    UNCLEAR_PATH.search(path)
    or any(chr(int(code, 16)) in UNRESERVED for code in ENCODED.findall(path))
    or not _utf8(path)
  )


# Both split on /. A prefix covers a path that starts with its parts.
def _under(path: list[str], prefixes: tuple[str, ...]) -> bool:
  return any(_covers(p.split("/"), path) for p in prefixes)


def _covers(prefix: list[str], path: list[str]) -> bool:
  return len(path) >= len(prefix) and all(
    part == seen or (part == "*" and seen)
    for part, seen in zip(prefix, path, strict=False)
  )


def _utf8(path: str) -> bool:
  try:
    unquote_to_bytes(path).decode("utf-8")
  except UnicodeDecodeError:
    return False
  return True


# No # : a query is added after the path.
CHECK_PATH = re.compile(r"/[\x21\x22\x24-\x7e]*")
CHECK_NAME = re.compile(r"[A-Za-z0-9._-]+")
# A browser's Cookie holds the gateway's own cookies; Host is the probe's own.
NOT_A_TOKEN = ("cookie", "host")
HEADER_NAME = re.compile(r"[A-Za-z0-9-]+")
# The frontend sets these itself and refuses a whole config that lets an app
# take one: fe/control.go checkTake.
FRONTEND_SETS = {
  "x-forwarded-for",
  "x-forwarded-host",
  "x-forwarded-proto",
  "x-forwarded-port",
  "x-real-ip",
  "forwarded",
  "cookie",
  "host",
  "connection",
  "proxy-connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
}


def take_problem(name: str) -> str:
  low = name.lower()
  if HEADER_NAME.fullmatch(name) is None:
    return f"{name!r} is not a header name"
  if low in FRONTEND_SETS or low.startswith("x-kelso-gw-"):
    return f"{name!r} is a header the gateway sets itself"
  return ""


def fits_header(value: str) -> bool:
  try:
    value.encode("latin-1")
  except UnicodeEncodeError:
    return False
  return value.isprintable()


# DNS labels, as the frontend takes host names: fe/control.go validHostname.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
SUBDOMAIN = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")


# `sent` are the headers the gateway itself sends the app: the frontend strips
# those from a request before the gateway sees it.
def check_ok(path: str, headers: list[str], query: list[str], sent=()) -> bool:
  names = [*headers, *query]
  not_a_token = {*NOT_A_TOKEN, *(name.lower() for name in sent)}
  return (
    CHECK_PATH.fullmatch(path) is not None
    and "//" not in path
    and bool(names)
    and all(CHECK_NAME.fullmatch(name) for name in names)
    and not any(name.lower() in not_a_token for name in headers)
  )


# Plain lower-case parts after a leading /. A * is one whole part, never the
# first or the last. One trailing / is allowed.
def open_path_ok(path) -> bool:
  if not isinstance(path, str):
    return False
  first, *parts = path.removesuffix("/").split("/")
  return (
    first == ""
    and bool(parts)
    and "*" not in (parts[0], parts[-1])
    and all(part == "*" or _plain(part) for part in parts)
  )


def _plain(part: str) -> bool:
  return part not in ("", ".", "..") and OPEN_PATH_CHARS.issuperset(part)


def app_name(app_id: str) -> str:
  return (
    app_id.removeprefix(OWN) if app_id.startswith(OWN) else app_id.rsplit(".", 1)[-1]
  )


# The frontend refuses its whole config over one host or upstream it cannot read.
def host_ok(sub: str, domain: str) -> bool:
  return bool(SUBDOMAIN.fullmatch(sub)) and len(f"{sub}.{domain}") <= 253


def upstream_problem(address: str, port: int) -> str:
  try:
    known = not ipaddress.ip_address(address).is_unspecified and "%" not in address
  except ValueError:
    known = HOST_NAME.fullmatch(address)
  if not known:
    return "An address is a host name or an IP address, such as 10.0.0.20."
  if not 0 < port < 65536:
    return "A port is a number from 1 to 65535."
  return ""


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
      app.routes[host] = Route(
        host,
        row["name"],
        row["desc"],
        _upstream(row),
        row["made_by"],
        SignIn.stored(json.loads(row["sign_in"])),
      )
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
  for name, value in result.get("headers", {}).items():
    if problem := take_problem(name):
      raise RuntimeError(f"it gave a header it cannot: {problem}")
    if not fits_header(value):
      raise RuntimeError(f"the header {name} has a value no header can carry")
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
    # Counts clear_cache calls: an answer asked for before one is not kept.
    self._cleared = 0
    self._fills = Shared()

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

  def cached_sign_in(self, app_id: str, route: str, app_account: str) -> dict | None:
    return self.sign_in_cache.get((app_id, route, app_account))

  def clear_cache(self, app_id: str) -> None:
    for key in [k for k in self.sign_in_cache if k[0] == app_id]:
      del self.sign_in_cache[key]
    self._fills.forget(lambda key: key[0] == app_id)
    self._cleared += 1

  async def host_apps(self, address: str) -> list[str]:
    answered = await asyncio.to_thread(self._ask, {"do": "apps"}, address)
    return answered["apps"]

  async def start_sign_in(
    self,
    app_id: str,
    route: str,
    app_account: str,
    *,
    origin: str = "",
    app_session_id: str = "",
  ) -> dict:
    key = (app_id, route, app_account)
    if not origin:
      if kept := self.sign_in_cache.get(key):
        return kept
      return await self._fills.ask(
        key, lambda: self._start_uncached(key, origin="", app_session_id="")
      )
    return await self._start_uncached(key, origin=origin, app_session_id=app_session_id)

  async def _start_uncached(self, key, *, origin: str, app_session_id: str) -> dict:
    app_id, route, app_account = key
    name, address = self._where(app_id)
    if app_session_id:
      accepts = ["cookies", "local_storage"]
    elif origin:
      accepts = ["headers", "cookies", "local_storage"]
    else:
      accepts = ["headers"]
    request = {
      "do": "start",
      "app": name,
      "route": route,
      "app_account": app_account,
      "accepts": accepts,
    }
    if origin:
      request["origin"] = origin
    if app_session_id:
      request["app_session_id"] = app_session_id
    cleared = self._cleared
    result = await asyncio.to_thread(self._ask, request, address)
    if "refused" in result:
      raise Refused(result["refused"])
    _checked(result, accepts).setdefault("headers", {})
    if not result.get("session") and cleared == self._cleared:
      self.sign_in_cache[key] = result
    return result

  async def end_sign_in(self, app_id: str, route: str, app_session_id: str) -> None:
    name, address = self._where(app_id)
    request = {
      "do": "end",
      "app": name,
      "route": route,
      "app_session_id": app_session_id,
    }
    await asyncio.to_thread(self._ask, request, address)
