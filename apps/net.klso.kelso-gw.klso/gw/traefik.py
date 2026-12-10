"""Traefik dynamic config generation from the gateway's routes and access rules."""

import logging
import os
import re
from pathlib import Path

import yaml

log = logging.getLogger("kelso.gw")
MAIN = "http://main:8000"
ADMIN = "http://main:8001"
# Where Traefik finds the certificate start.sh makes.
ADMIN_CERT, ADMIN_KEY = "/traefik/admin.crt", "/traefik/admin.key"


def traefik_config(loaded_apps, access, domain: str, auth_host: str) -> dict:
  """Traefik's dynamic config for all currently routed apps."""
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
  middlewares = {"gw-https": {"redirectScheme": {"scheme": "https"}}}
  for app in sorted(loaded_apps.values(), key=lambda a: a.id):
    key = re.sub(r"[^a-z0-9]", "-", app.id.lower())
    paused = app.id in access and access[app.id].paused
    if paused:
      for i, (host, _) in enumerate(app.routes):
        routers[f"{key}-{i}"] = {
          "entryPoints": ["websecure"],
          "rule": f"Host(`{host}`)",
          "service": "gw-main",
        }
        if tls := _nested_tls(host, domain):
          routers[f"{key}-{i}"]["tls"] = tls
      continue
    gateway = app.id in access and access[app.id].auth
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
  # What Traefik serves when no route's certificate fits: the admin page.
  ours = {"certFile": ADMIN_CERT, "keyFile": ADMIN_KEY}
  return {"http": http, "tls": {"stores": {"default": {"defaultCertificate": ours}}}}


def _nested_tls(host: str, domain: str):
  """A certificate for a name two or more labels under the domain, or None.

  The entrypoint's own certificate covers the domain and one label under it.
  """
  parent = host.split(".", 1)[1]
  if parent == domain:
    return None
  return {"certResolver": "dns", "domains": [{"main": f"*.{parent}"}]}


def write_traefik(
  traefik_dir: Path, loaded_apps, access, domain: str, auth_host: str
) -> None:
  path = traefik_dir / "dynamic.yml"
  text = yaml.safe_dump(
    traefik_config(loaded_apps, access, domain, auth_host), sort_keys=False
  )
  if path.exists() and path.read_text() == text:
    return
  # Traefik's file provider skips names that don't end in .yml, .yaml or .toml.
  temp = traefik_dir / ".dynamic.yml.tmp"
  temp.write_text(text)
  os.replace(temp, path)
  log.info("Wrote %s", path)
