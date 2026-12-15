import logging
import os
import re
from pathlib import Path

import yaml

log = logging.getLogger("kelso.gw")
MAIN = "http://main:8000"
ADMIN = "http://main:8001"
# start.sh makes this certificate.
ADMIN_CERT, ADMIN_KEY = "/traefik/admin.crt", "/traefik/admin.key"
# proxy.sh sets it on every request through 443. A route whose upstream is the
# gateway itself would otherwise publish the admin page there.
# Traefik drops what a client names in `Connection` before this is set, so a
# client cannot have it removed: checked on the pinned image, to check again
# on a new one.
PUBLIC_HEADER = "X-Kelso-Gw-Public"
# Only the admin entry point sets it, with a key made at start. The admin
# service answers nothing without it, so a route straight to that service
# reaches no page whatever happens to the header above.
ADMIN_HEADER = "X-Kelso-Gw-Admin"


def traefik_config(
  loaded_apps, access, domain: str, auth_host: str, admin_key: str
) -> dict:
  routers = {
    "gw-auth": {
      "entryPoints": ["websecure"],
      "rule": f"Host(`{auth_host}`)",
      "service": "gw-main",
    },
    "gw-admin": {
      "entryPoints": ["admin"],
      "rule": "PathPrefix(`/`)",
      "service": "gw-admin",
      "middlewares": ["gw-admin-key"],
      "tls": {},
    },
    "gw-https": {
      "entryPoints": ["web"],
      "rule": f"HostRegexp(`^(.+\\.)?{re.escape(domain)}$`)",
      "middlewares": ["gw-https"],
      "service": "noop@internal",
    },
  }
  services = {
    "gw-main": {"loadBalancer": {"servers": [{"url": MAIN}]}},
    "gw-admin": {"loadBalancer": {"servers": [{"url": ADMIN}]}},
  }
  middlewares = {
    "gw-https": {"redirectScheme": {"scheme": "https"}},
    "gw-public": {"headers": {"customRequestHeaders": {PUBLIC_HEADER: "1"}}},
    "gw-admin-key": {"headers": {"customRequestHeaders": {ADMIN_HEADER: admin_key}}},
  }
  for app in sorted(loaded_apps.values(), key=lambda a: a.id):
    key = re.sub(r"[^a-z0-9]", "-", app.id.lower())
    allowed = access(app.id)
    if allowed.paused:
      for i, host in enumerate(app.routes):
        routers[f"{key}-{i}"] = {
          "entryPoints": ["websecure"],
          "rule": f"Host(`{host}`)",
          "service": "gw-main",
        }
        if tls := _nested_tls(host, domain):
          routers[f"{key}-{i}"]["tls"] = tls
      continue
    gateway, internet = allowed.auth, allowed.internet
    for i, route in enumerate(app.routes.values()):
      name = f"{key}-{i}"
      host, upstream, sign_in = route.host, route.upstream, route.sign_in
      asks = gateway or not internet or bool(sign_in.login_paths)
      if asks:
        names = ["Cookie", *sign_in.header_names] if gateway else []
        middlewares[f"{name}-auth"] = {
          "forwardAuth": {
            "address": f"{MAIN}/forward-auth",
            "authResponseHeaders": names,
            "trustForwardHeader": False,
            "maxResponseBodySize": 65536,
          }
        }
      if sign_in.header_names:
        # An empty value removes the header: only the gateway may say who is
        # signed in.
        strip = {"customRequestHeaders": dict.fromkeys(sign_in.header_names, "")}
        middlewares[f"{name}-strip"] = {"headers": strip}
      services[name] = {"loadBalancer": {"servers": [{"url": upstream}]}}
      if upstream.startswith("https:"):
        services[name]["loadBalancer"]["serversTransport"] = "gw-any-cert"
      routers[name] = {
        "entryPoints": ["websecure"],
        "rule": f"Host(`{host}`)",
        "service": name,
      }
      wares = [f"{name}-strip"] * bool(sign_in.header_names) + [f"{name}-auth"] * asks
      if wares:
        routers[name]["middlewares"] = wares
      if gateway:
        routers[f"{name}-kelso"] = {
          "entryPoints": ["websecure"],
          "rule": f"Host(`{host}`) && PathPrefix(`/.kelso/`)",
          "priority": 1000,
          "service": "gw-main",
        }
      if tls := _nested_tls(host, domain):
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
  # Served when no route's certificate fits.
  ours = {"certFile": ADMIN_CERT, "keyFile": ADMIN_KEY}
  return {"http": http, "tls": {"stores": {"default": {"defaultCertificate": ours}}}}


# The entrypoint's own certificate covers the domain and one label under it.
def _nested_tls(host: str, domain: str):
  parent = host.split(".", 1)[1]
  if parent == domain:
    return None
  return {"certResolver": "dns", "domains": [{"main": f"*.{parent}"}]}


def write_traefik(
  traefik_dir: Path, loaded_apps, access, domain: str, auth_host: str, admin_key: str
) -> None:
  path = traefik_dir / "dynamic.yml"
  text = yaml.safe_dump(
    traefik_config(loaded_apps, access, domain, auth_host, admin_key),
    sort_keys=False,
  )
  if path.exists() and path.read_text() == text:
    return
  # Traefik's file provider skips names that don't end in .yml, .yaml or .toml.
  temp = traefik_dir / ".dynamic.yml.tmp"
  temp.write_text(text)
  os.replace(temp, path)
  log.info("Wrote %s", path)
