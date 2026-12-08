"""App files, the values their sign-in headers reference, and Traefik's config.

Kelso writes one file per app into $GW_APPS; this module only reads them. It is
the only writer of $GW_TRAEFIK. Values from kelsod stay in memory, never logged.
"""

import http.client
import json
import logging
import os
import re
import socket
import string
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import yaml

log = logging.getLogger("kelso.gw")
APPS_DIR = Path(os.environ.get("GW_APPS", "/gateway/apps"))
TRAEFIK = Path(os.environ.get("GW_TRAEFIK", "/traefik"))
DOMAIN = os.environ.get("GW_DOMAIN", "").strip().lower()
AUTH_LABEL = os.environ.get("GW_AUTH_SUBDOMAIN") or "auth"
LOCAL = "local"
SOCKET = os.environ.get("KELSO_GATEWAY_SOCKET", "")
API = os.environ.get("KELSO_GATEWAY_API", "").strip()
MAIN = "http://main:8000"
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class EnvTemplate(string.Template):
  idpattern = r"(?a:[_a-z][_a-z0-9-]*(?:\.[_a-z0-9-]+){0,2})"


def norm_host(host):
  return (host or "").split(":")[0].lower()


def domains():
  return [LOCAL, DOMAIN] if DOMAIN else [LOCAL]


def host_domain(host):
  """Which of the gateway's domains a host is under, or None."""
  host = norm_host(host)
  return next((d for d in reversed(domains()) if host.endswith(f".{d}")), None)


def scheme(domain):
  return "http" if domain == LOCAL else "https"


def origin(host):
  return f"{scheme(host_domain(host))}://{host}"


def auth_host(domain):
  return f"{AUTH_LABEL}.{domain}"


@dataclass
class App:
  id: str
  routes: list[tuple[str, str]] = field(default_factory=list)
  level: str | None = None
  user_header: str = ""
  headers: dict[str, str] = field(default_factory=dict)
  entry_path: str = ""
  accounts: list[str] = field(default_factory=list)

  @property
  def name(self):
    return self.id.rsplit(".", 1)[-1]

  @property
  def hosts(self):
    return [host for host, _ in self.routes]


loaded: dict[str, App] = {}
values: dict[str, dict[str, str]] = {}
_seen: dict[Path, float] | None = None
_by_file: dict[Path, str] = {}


def scan():
  """Reread changed app files. The ids of apps whose file went, or None if no change."""
  global _seen
  files = {}
  if APPS_DIR.is_dir():
    files = {path: path.stat().st_mtime for path in APPS_DIR.glob("*.toml")}
  if _seen is not None and files == _seen:
    return None
  prev = _seen or {}
  gone = []
  for path in prev.keys() - files.keys():
    if app_id := _by_file.pop(path, None):
      loaded.pop(app_id, None)
      values.pop(app_id, None)
      gone.append(app_id)
  for path, mtime in files.items():
    if prev.get(path) == mtime:
      continue
    if old := _by_file.pop(path, None):
      loaded.pop(old, None)
    try:
      app = _read(path)
    except (OSError, ValueError, KeyError, TypeError) as e:
      log.error("Skipped %s: %s", path.name, e)
      continue
    loaded[app.id] = app
    _by_file[path] = app.id
    if any(EnvTemplate(v).get_identifiers() for v in app.headers.values()):
      fetch_values(app)
  _seen = dict(files)
  return gone


def _read(path):
  data = tomllib.loads(path.read_text())
  app = App(id=data["app"])
  skipped = []
  for route in data.get("routes", []):
    host = f"{route['subdomain']}.{route['domain']}"
    if route["domain"] not in domains():
      skipped.append(host)
      continue
    address = route["address"]
    address = "host.docker.internal" if address in LOOPBACK else address
    address = f"[{address}]" if ":" in address else address
    upstream = f"{route.get('scheme', 'http')}://{address}:{route['port']}"
    app.routes.append((host, upstream))
  if skipped:
    message = "%s: %s not served: this gateway serves %s. Set its domain with %s"
    fix = "`kelso config kelso-gw domain=<domain>`"
    log.error(message, path.name, ", ".join(skipped), " and ".join(domains()), fix)
  sign_in = data.get("sign_in", {})
  if sign_in.get("level") == "header":
    app.level = "header"
    app.user_header = sign_in["user_header"]
    app.headers = dict(sign_in.get("headers", {}))
    app.entry_path = sign_in.get("entry_path", "")
  app.accounts = list(sign_in.get("accounts", []))
  return app


def by_host(host):
  host = norm_host(host)
  return next((app for app in loaded.values() if host in app.hosts), None)


class _UnixConnection(http.client.HTTPConnection):
  def __init__(self, path, timeout):
    super().__init__("localhost", timeout=timeout)
    self._unix_path = path

  def connect(self):
    self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    self.sock.settimeout(self.timeout)
    self.sock.connect(self._unix_path)


def _kelsod(path):
  if API:
    host, _, port = API.split("://", 1)[-1].rstrip("/").rpartition(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
  else:
    conn = _UnixConnection(SOCKET, timeout=5)
  try:
    conn.request("GET", path)
    response = conn.getresponse()
    body = json.loads(response.read())
  finally:
    conn.close()
  if response.status >= 400:
    raise RuntimeError(body.get("error", f"kelsod answered {response.status}"))
  return body


def fetch_values(app):
  where = API or SOCKET
  try:
    values[app.id] = _kelsod(f"/sign-in/{app.id}/secrets")["values"]
  except (OSError, ValueError, KeyError, RuntimeError) as e:
    values.pop(app.id, None)
    log.error(
      "Could not get %s's sign-in values from kelsod at %s: %s", app.id, where, e
    )


def _missing(app):
  have = values.get(app.id, {})
  names = {n for v in app.headers.values() for n in EnvTemplate(v).get_identifiers()}
  return sorted(n for n in names if not have.get(n))


def needs_values(app):
  return bool(_missing(app))


def sign_in_headers(app, account):
  """Headers that sign a visitor in as an app account. RuntimeError names a gap."""
  if _missing(app):
    fetch_values(app)
  if missing := _missing(app):
    raise RuntimeError(
      f"{app.id}'s [sign_in] headers reference {', '.join(missing)}, "
      "which kelsod gave no value for"
    )
  have = values.get(app.id, {})
  out = {k: EnvTemplate(v).substitute(have) for k, v in app.headers.items()}
  out[app.user_header] = account
  return out


def traefik_config(access):
  routers = {
    f"gw-auth-{i}": {
      "entryPoints": [_entry(auth_host(domain))],
      "rule": f"Host(`{auth_host(domain)}`)",
      "service": "gw-main",
    }
    for i, domain in enumerate(domains())
  }
  services = {"gw-main": {"loadBalancer": {"servers": [{"url": MAIN}]}}}
  middlewares = {}
  if DOMAIN:
    middlewares["gw-https"] = {"redirectScheme": {"scheme": "https"}}
    routers["gw-https"] = {
      "entryPoints": ["web"],
      "rule": f"HostRegexp(`^(.+\\.)?{re.escape(DOMAIN)}$`)",
      "middlewares": ["gw-https"],
      "service": "noop@internal",
    }
  for app in sorted(loaded.values(), key=lambda a: a.id):
    key = app.id.replace(".", "-")
    gateway = access.get(app.id) == "gateway"
    if gateway:
      names = ["Cookie", *([app.user_header] if app.level else []), *app.headers]
      middlewares[f"{key}-auth"] = {
        "forwardAuth": {
          "address": f"{MAIN}/forward-auth",
          "authResponseHeaders": names,
          "trustForwardHeader": False,
          "maxResponseBodySize": 65536,
        }
      }
    for i, (host, upstream) in enumerate(app.routes):
      name = f"{key}-{i}"
      services[name] = {"loadBalancer": {"servers": [{"url": upstream}]}}
      if upstream.startswith("https:"):
        services[name]["loadBalancer"]["serversTransport"] = "gw-any-cert"
      routers[name] = {
        "entryPoints": [_entry(host)],
        "rule": f"Host(`{host}`)",
        "service": name,
      }
      if gateway:
        routers[name]["middlewares"] = [f"{key}-auth"]
        routers[f"{name}-kelso"] = {
          "entryPoints": [_entry(host)],
          "rule": f"Host(`{host}`) && PathPrefix(`/.kelso/`)",
          "priority": 1000,
          "service": "gw-main",
        }
  # Apps on https serve kelso's self-signed certificates.
  transports = {"gw-any-cert": {"insecureSkipVerify": True}}
  http = {"routers": routers, "services": services, "serversTransports": transports}
  if middlewares:
    http["middlewares"] = middlewares
  return {"http": http}


def _entry(host):
  return "web" if host_domain(host) == LOCAL else "websecure"


def write_traefik(access):
  path = TRAEFIK / "dynamic.yml"
  text = yaml.safe_dump(traefik_config(access), sort_keys=False)
  if path.exists() and path.read_text() == text:
    return
  # Traefik's file provider skips names that don't end in .yml, .yaml or .toml.
  temp = TRAEFIK / ".dynamic.yml.tmp"
  temp.write_text(text)
  os.replace(temp, path)
  log.info("Wrote %s for %d apps", path, len(loaded))
