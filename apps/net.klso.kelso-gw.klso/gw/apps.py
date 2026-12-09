"""Routed apps, Traefik config generation, and kelsod sign-in calls.

Routes and app sign-in metadata live in SQLite (`db`). Rendered sign-in headers
from kelsod stay in memory only, never written to disk or logged.
"""

import asyncio
import http.client
import json
import logging
import os
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path

import db
import yaml

log = logging.getLogger("kelso.gw")
TRAEFIK = Path(os.environ.get("GW_TRAEFIK", "/traefik"))
DOMAIN = os.environ.get("GW_DOMAIN", "").strip().lower()
AUTH_LABEL = os.environ.get("GW_AUTH_SUBDOMAIN") or "auth"
SOCKET = os.environ.get("KELSO_GATEWAY_SOCKET", "")
API = os.environ.get("KELSO_GATEWAY_API", "").strip()
MAIN = "http://main:8000"
ADMIN = "http://main:8001"
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# A route added on the admin page is its own app, "route:<subdomain>". A kelso
# app id cannot hold a colon.
OWN = "route:"

sign_in_cache: dict[tuple[str, str], dict] = {}


def norm_host(host):
  return (host or "").split(":")[0].lower()


def auth_host():
  return f"{AUTH_LABEL}.{DOMAIN}"


def origin(host):
  return f"https://{host}"


@dataclass
class App:
  id: str
  routes: list[tuple[str, str]] = field(default_factory=list)
  level: str | None = None
  header_names: list[str] = field(default_factory=list)
  accounts: list[str] = field(default_factory=list)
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


def app_key(app_id: str, token: str) -> str:
  """What this gateway calls a token's app: its id, with "@<token>" on another host."""
  return app_id if db.token_address(token) == db.THIS_HOST else f"{app_id}@{token}"


def app_name(app_id):
  """What the admin and sign-in pages call an app, routed or not."""
  return App(app_id).name


def _upstream(row):
  address = row["address"]
  address = "host.docker.internal" if address in LOOPBACK else address
  address = f"[{address}]" if ":" in address else address
  return f"{row['scheme']}://{address}:{row['port']}"


_loaded: tuple[int, dict[str, App]] | None = None


def loaded() -> dict[str, App]:
  """Every app with a route on this gateway's domain. Do not change the result."""
  global _loaded
  if _loaded is None or _loaded[0] != db.routes_version:
    _loaded = (db.routes_version, _read_loaded())
  return _loaded[1]


def _read_loaded() -> dict[str, App]:
  meta = db.apps_meta()
  found: dict[str, App] = {}
  for row in db.routes():
    if row["domain"] != DOMAIN:
      continue
    app_id = row["app"]
    app = found.get(app_id)
    if app is None:
      info = meta.get(app_id, {})
      app = App(
        id=app_id,
        level=info.get("level"),
        header_names=list(info.get("header_names", [])),
        accounts=list(info.get("accounts", [])),
      )
      found[app_id] = app
    host = f"{row['subdomain']}.{row['domain']}"
    app.routes.append((host, _upstream(row)))
    app.made_by[host] = row["made_by"]
  return found


def by_host(host) -> App | None:
  host = norm_host(host)
  return next((app for app in loaded().values() if host in app.hosts), None)


class _UnixConnection(http.client.HTTPConnection):
  def __init__(self, path, timeout):
    super().__init__("localhost", timeout=timeout)
    self._unix_path = path

  def connect(self):
    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    self.sock.settimeout(self.timeout)
    self.sock.connect(self._unix_path)


def _kelsod(method, path, payload=None, timeout=5):
  if API:
    host, _, port = API.split("://", 1)[-1].rstrip("/").rpartition(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
  else:
    conn = _UnixConnection(SOCKET, timeout=timeout)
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


def _ask(request: dict, address: str = "") -> dict:
  """kelsod's answer to a sign-in request, for this host or "host" / "user@host"."""
  if address:
    user, _, host = address.rpartition("@")
    request = request | {"host": host} | ({"user": user} if user else {})
  try:
    # Longer than kelsod waits on a sign-in command, and on ssh before that, so
    # its reason arrives and not our timeout.
    return _kelsod("POST", "/sign-in", request, timeout=35 if address else 20)
  except (OSError, ValueError, KeyError) as e:
    raise RuntimeError(f"kelsod at {API or SOCKET}: {e}") from e


def host_apps(address: str) -> list[str]:
  """The apps a far kelso host can be asked about. Raises RuntimeError."""
  return _ask({"do": "apps"}, address)["apps"]


def clear_sign_in_cache(app_id: str) -> None:
  for key in [k for k in sign_in_cache if k[0] == app_id]:
    del sign_in_cache[key]


class Refused(RuntimeError):
  """The app's host will not sign this visitor in; asking again will not change it."""


def _where(app_id: str) -> tuple[str, str]:
  """The app id its host knows, and the host's address ("" for this host)."""
  name, _, token = app_id.partition("@")
  address = db.token_address(token) if token else ""
  if token and not address:
    raise RuntimeError(f"The token {token} was deleted, so {name}'s host is not known")
  return name, address


# What a result may give a browser. A cookie's name is an RFC 6265 token and
# its value that RFC's cookie-octets, so neither needs quoting or escaping.
COOKIE_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
COOKIE_VALUE = re.compile(r"[\x21\x23-\x2B\x2D-\x3A\x3C-\x5B\x5D-\x7E]*")
OUR_COOKIE_PREFIX = "__Host-kelso_gw"
# A result is started again no sooner than this, or a browser would loop, and
# no later than its cookies last.
EXPIRES_IN = (60, 400 * 86400)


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


async def start_sign_in(
  app_id: str, account: str, *, origin: str = "", session_id: str = ""
) -> dict:
  """The result that signs a visitor in, asked of the app's host.

  With `origin` a browser is being linked to that host: the host is asked
  afresh, and may answer with cookies and storage for the browser, for the app
  session `session_id` if the app starts those. Without it, a result kept from
  before will do. One for a visitor alone is never kept. Raises Refused, or
  RuntimeError when the host cannot answer or its result cannot be used.
  """
  key = (app_id, account)
  if not origin and (kept := sign_in_cache.get(key)):
    return kept
  name, address = _where(app_id)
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
  result = await asyncio.to_thread(_ask, request, address)
  if "refused" in result:
    raise Refused(result["refused"])
  _checked(result, accepts).setdefault("headers", {})
  if not result.get("session"):
    sign_in_cache[key] = result
  return result


async def end_sign_in(app_id: str, session_id: str) -> None:
  """Ends an app session the gateway started. Raises RuntimeError."""
  name, address = _where(app_id)
  request = {"do": "end", "app": name, "session_id": session_id}
  await asyncio.to_thread(_ask, request, address)


def traefik_config(access):
  routers = {
    "gw-auth": {
      "entryPoints": ["websecure"],
      "rule": f"Host(`{auth_host()}`)",
      "service": "gw-main",
    },
    "gw-admin": {
      "entryPoints": ["admin"],
      "rule": "PathPrefix(`/`)",
      "service": "gw-admin",
      "tls": {},
    },
    "gw-https": {
      "entryPoints": ["web"],
      "rule": f"HostRegexp(`^(.+\\.)?{re.escape(DOMAIN)}$`)",
      "middlewares": ["gw-https"],
      "service": "noop@internal",
    },
  }
  services = {
    "gw-main": {"loadBalancer": {"servers": [{"url": MAIN}]}},
    "gw-admin": {"loadBalancer": {"servers": [{"url": ADMIN}]}},
  }
  middlewares = {"gw-https": {"redirectScheme": {"scheme": "https"}}}
  apps_now = loaded()
  for app in sorted(apps_now.values(), key=lambda a: a.id):
    key = re.sub(r"[^a-z0-9]", "-", app.id.lower())
    gateway = access.get(app.id) == "passcode"
    if gateway:
      names = ["Cookie", *app.header_names]
      middlewares[f"{key}-auth"] = {
        "forwardAuth": {
          "address": f"{MAIN}/forward-auth",
          "authResponseHeaders": names,
          "trustForwardHeader": False,
          "maxResponseBodySize": 65536,
        }
      }
    if app.header_names:
      # An empty value removes the header: only the gateway may say who is signed in.
      strip = {"customRequestHeaders": dict.fromkeys(app.header_names, "")}
      middlewares[f"{key}-strip"] = {"headers": strip}
    for i, (host, upstream) in enumerate(app.routes):
      name = f"{key}-{i}"
      services[name] = {"loadBalancer": {"servers": [{"url": upstream}]}}
      if upstream.startswith("https:"):
        services[name]["loadBalancer"]["serversTransport"] = "gw-any-cert"
      routers[name] = {
        "entryPoints": ["websecure"],
        "rule": f"Host(`{host}`)",
        "service": name,
      }
      wares = [f"{key}-strip"] * bool(app.header_names) + [f"{key}-auth"] * gateway
      if wares:
        routers[name]["middlewares"] = wares
      if gateway:
        routers[f"{name}-kelso"] = {
          "entryPoints": ["websecure"],
          "rule": f"Host(`{host}`) && PathPrefix(`/.kelso/`)",
          "priority": 1000,
          "service": "gw-main",
        }
      if tls := _nested_tls(host):
        routers[name]["tls"] = tls
        if gateway:
          routers[f"{name}-kelso"]["tls"] = tls
  # Apps on https serve kelso's self-signed certificates.
  transports = {"gw-any-cert": {"insecureSkipVerify": True}}
  http = {
    "routers": routers,
    "services": services,
    "middlewares": middlewares,
    "serversTransports": transports,
  }
  return {"http": http}


def _nested_tls(host):
  """A certificate for a name two or more labels under the domain, or None.

  The entrypoint's own certificate covers the domain and one label under it.
  """
  parent = host.split(".", 1)[1]
  if parent == DOMAIN:
    return None
  return {"certResolver": "dns", "domains": [{"main": f"*.{parent}"}]}


def write_traefik(access):
  path = TRAEFIK / "dynamic.yml"
  text = yaml.safe_dump(traefik_config(access), sort_keys=False)
  if path.exists() and path.read_text() == text:
    return
  # Traefik's file provider skips names that don't end in .yml, .yaml or .toml.
  temp = TRAEFIK / ".dynamic.yml.tmp"
  temp.write_text(text)
  os.replace(temp, path)
  log.info("Wrote %s", path)
