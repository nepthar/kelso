from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from time import time
from typing import TYPE_CHECKING, Any

import requests

from kelso.lib.apps import AppID
from kelso.lib.config import (
  NONE_ROUTE_PROVIDER_TAG,
  RouteAddressError,
  RouteProviderEntry,
  set_route_address,
  set_route_provider,
)
from kelso.lib.configflow import ConfigField, ConfigRequest
from kelso.lib.store import KelsoStore

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

logger = logging.getLogger("kelso.routes")


class RouteProviderError(RuntimeError):
  pass


class RouteProviderUnreachable(RouteProviderError):
  pass


def refuse_foreign_route(domain_name: str, owner: str | None) -> RouteProviderError:
  owner_desc = f"app {owner!r}" if owner else "a non-Kelso proxy host"
  return RouteProviderError(
    f"Refusing to replace {domain_name}; it is already owned by {owner_desc}"
  )


def route_ip(ctx: KelsoCtx) -> str:
  """The address route providers send traffic to: route_address's first."""
  try:
    address = ctx.config.route_address.first()
  except RouteAddressError as e:
    raise RouteProviderError(str(e)) from e
  if not address:
    raise RouteProviderError("route_address is unset, so routes have nowhere to point")
  return address


class RouteProvider:
  # The config `kind` that selects this provider; PROVIDERS is keyed by it.
  KIND: str = ""
  # `args` keys that must be present and non-empty in the provider's block.
  REQUIRED_ARGS: tuple[str, ...] = ()
  # What `kelso route add-provider` asks for.
  FIELDS: tuple[ConfigField, ...] = ()
  kelso_domain = ""

  @classmethod
  def config_fields(cls) -> tuple[ConfigField, ...]:
    return cls.FIELDS

  @classmethod
  def from_config(
    cls, tag: str, conf: RouteProviderEntry, ctx: KelsoCtx
  ) -> RouteProvider:
    """Built from its config block: `<name>_secret` args arrive as the secret."""
    missing = [name for name in cls.REQUIRED_ARGS if not conf.args.get(name)]
    if missing:
      raise RouteProviderError(
        f"route_provider.{tag}.args: missing {missing}; needs {cls.REQUIRED_ARGS}"
      )
    args = dict(conf.args)
    for name in [name for name in args if name.endswith("_secret")]:
      ref = args.pop(name)
      args[name.removesuffix("_secret")] = ctx.kelso_db.get_secret(ref)
      if not args[name.removesuffix("_secret")]:
        raise RouteProviderError(
          f"Missing host secret {ref!r}. Set it with `kelso secret set {ref}`, "
          f"which asks for the value"
        )
    return cls(
      kelso_domain=conf.domain,
      route_address=route_ip(ctx),
      kelso_db=ctx.kelso_db,
      **args,
    )

  def _subdomain(self, hostname: str) -> str | None:
    """`hostname`'s label, when it is directly under this provider's domain."""
    label, _, domain = hostname.partition(".")
    return label if label and domain == self.kelso_domain else None

  def register_route(
    self, app: AppID, port: int, subdomain: str, domain: str, scheme: str = "http"
  ):
    raise NotImplementedError

  def unregister_route(self, subdomain: str, domain: str):
    raise NotImplementedError

  def list_routes(self) -> list[tuple[str, str]]:
    raise NotImplementedError

  def route_owners(self) -> dict[str, str | None]:
    raise NotImplementedError

  def validate(self) -> list[str]:
    raise NotImplementedError


class NoopRouteProvider(RouteProvider):
  KIND = "noop"

  @classmethod
  def from_config(
    cls, tag: str, conf: RouteProviderEntry, ctx: KelsoCtx
  ) -> NoopRouteProvider:
    return cls(domain=conf.domain)

  def __init__(self, domain: str = ""):
    self.domain = domain
    self.routes: dict[str, str] = {}
    self.owners: dict[str, str] = {}

  def register_route(
    self, app: AppID, port: int, subdomain: str, domain: str, scheme: str = "http"
  ):
    route = f"{subdomain}.{domain}"
    owner = self.owners.get(subdomain)
    if owner is not None and owner != app:
      raise refuse_foreign_route(route, owner)
    self.routes[subdomain] = f":{port}"
    self.owners[subdomain] = app
    logger.warning(f"Noop route provider - {app} registered {route}")

  def unregister_route(self, subdomain: str, domain: str):
    logger.debug(f"Noop route provider - Unregister {subdomain}.{domain}")
    self.routes.pop(subdomain, None)
    self.owners.pop(subdomain, None)

  def list_routes(self) -> list[tuple[str, str]]:
    return sorted(self.routes.items())

  def route_owners(self) -> dict[str, str | None]:
    return {subdomain: self.owners.get(subdomain) for subdomain in self.routes}

  def validate(self) -> list[str]:
    return []


class NginxProxyManagerRouteProvider(RouteProvider):
  KIND = "nginx_proxy_manager"
  REQUIRED_ARGS = ("endpoint", "email", "password_secret")
  FIELDS = (
    ConfigField(name="endpoint", desc="NPM's admin URL, e.g. http://npm-host:81"),
    ConfigField(name="email", desc="Login for the NPM admin account"),
    ConfigField(name="password", secret=True, desc="Password for that account"),
  )
  # Refresh slightly ahead of the real expiry to avoid racing the clock.
  TOKEN_REFRESH_LEEWAY = 60  # seconds
  _TOKEN_KEY = "npm_token"

  def __init__(
    self,
    endpoint: str,
    email: str,
    password: str,
    kelso_domain: str,
    route_address: str,
    kelso_db: KelsoStore | None = None,
    # A string when it comes from config.toml, where every arg is one.
    timeout: float | str = 30.0,
  ):
    self.endpoint, self.email, self._password = endpoint.rstrip("/"), email, password
    self.kelso_domain = kelso_domain
    # LAN IP/hostname of the docker host that NPM forwards traffic to. The
    # app's published port is reachable there.
    self.route_address = route_address
    self._kelso_db = kelso_db
    self._token, expire = kelso_db.get_token(self._TOKEN_KEY) if kelso_db else (None, 0)
    self._token_expire = expire or 0.0
    self._timeout = float(timeout)
    self._session = requests.Session()

  def _fetch_token(self) -> str:
    if self._token and self._token_expire - self.TOKEN_REFRESH_LEEWAY > time():
      return self._token
    if not self.email or not self._password:
      raise RouteProviderError("NPM email and password are required to authenticate")
    try:
      resp = self._session.post(
        f"{self.endpoint}/api/tokens",
        json={"identity": self.email, "secret": self._password},
        timeout=self._timeout,
      )
    except requests.RequestException as e:
      raise RouteProviderUnreachable(
        f"Could not reach NPM at {self.endpoint}: {e}"
      ) from e
    if resp.status_code == 401:
      raise RouteProviderError("NPM rejected the credentials (401)")
    resp.raise_for_status()
    data = resp.json()
    if data.get("requires_2fa"):
      raise RouteProviderError(
        "This NPM account has 2FA enabled, which kelso does not support"
      )
    self._token = data["token"]
    expires = datetime.fromisoformat(data["expires"].replace("Z", "+00:00"))
    self._token_expire = expires.timestamp()
    if self._kelso_db is not None:
      self._kelso_db.set_token(self._TOKEN_KEY, self._token, int(self._token_expire))
    return self._token

  def _request(self, method: str, path: str, **kwargs):
    headers = {"Authorization": f"Bearer {self._fetch_token()}"}
    try:
      resp = self._session.request(
        method, self.endpoint + path, headers=headers, timeout=self._timeout, **kwargs
      )
    except requests.RequestException as e:
      raise RouteProviderUnreachable(f"NPM {method} {path} failed: {e}") from e
    if not resp.ok:
      raise RouteProviderError(
        f"NPM {method} {path} returned {resp.status_code}: {resp.text}"
      )
    return resp.json() if resp.content else None

  def _wildcard_certificate_id(self) -> int | None:
    wildcard = f"*.{self.kelso_domain}"
    for cert in self._request("GET", "/api/nginx/certificates") or []:
      if wildcard in cert.get("domain_names", []):
        return cert["id"]
    return None

  def _find_proxy_host(self, domain_name: str) -> dict | None:
    for host in self._request("GET", "/api/nginx/proxy-hosts") or []:
      if domain_name in host.get("domain_names", []):
        return host
    return None

  def validate(self) -> list[str]:
    try:
      self._fetch_token()
      if self._wildcard_certificate_id() is None:
        return [f"NPM has no wildcard certificate for *.{self.kelso_domain}"]
    except RouteProviderError as e:
      return [f"Could not list NPM certificates: {e}" if self._token else str(e)]
    return []

  def register_route(
    self, app: AppID, port: int, subdomain: str, domain: str, scheme: str = "http"
  ):
    domain_name = f"{subdomain}.{domain}" if subdomain else domain
    cert_id = self._wildcard_certificate_id()
    if cert_id is None:
      raise RouteProviderError(
        f"NPM has no wildcard certificate for *.{self.kelso_domain}; "
        f"refusing to publish {domain_name}"
      )
    payload = {
      "domain_names": [domain_name],
      "forward_scheme": scheme,
      "forward_host": self.route_address,
      "forward_port": port,
      "access_list_id": 0,
      "certificate_id": cert_id,
      "ssl_forced": True,
      "http2_support": True,
      "hsts_enabled": False,
      "hsts_subdomains": False,
      "block_exploits": True,
      "caching_enabled": False,
      "allow_websocket_upgrade": True,
      "advanced_config": "",
      "locations": [],
      "meta": {"kelso_app": app},
    }
    existing = self._find_proxy_host(domain_name)
    owner = (existing.get("meta") or {}).get("kelso_app") if existing else app
    if owner != app:
      raise refuse_foreign_route(domain_name, owner)
    doing = "updating" if existing else "creating"
    to = f"{self.route_address}:{port}"
    logger.info("%s NPM proxy host for %s -> %s", doing, domain_name, to)
    if existing:
      self._request("PUT", f"/api/nginx/proxy-hosts/{existing['id']}", json=payload)
    else:
      self._request("POST", "/api/nginx/proxy-hosts", json=payload)

  def unregister_route(self, subdomain: str, domain: str):
    domain_name = f"{subdomain}.{domain}" if subdomain else domain
    existing = self._find_proxy_host(domain_name)
    if existing:
      logger.info("deleting NPM proxy host for %s", domain_name)
      self._request("DELETE", f"/api/nginx/proxy-hosts/{existing['id']}")

  def _kelso_proxy_hosts(self) -> list[tuple[str, dict]]:
    return [
      (subdomain, host)
      for host in self._request("GET", "/api/nginx/proxy-hosts") or []
      for name in host.get("domain_names", [])
      if (subdomain := self._subdomain(name))
    ]

  def list_routes(self) -> list[tuple[str, str]]:
    return [
      (subdomain, f"{host.get('forward_host', '?')}:{host.get('forward_port', '?')}")
      for subdomain, host in self._kelso_proxy_hosts()
    ]

  def route_owners(self) -> dict[str, str | None]:
    return {
      subdomain: (host.get("meta") or {}).get("kelso_app")
      for subdomain, host in self._kelso_proxy_hosts()
    }


# Addresses that resolve to the cloudflared container rather than the host.
LOOPBACK_ADDRESSES = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


class CloudflareTunnelRouteProvider(RouteProvider):
  KIND = "cloudflare_tunnel"
  REQUIRED_ARGS = ("account_id", "tunnel_id", "api_token_secret")
  FIELDS = (
    ConfigField(name="account_id", desc="Account id from the dashboard URL"),
    ConfigField(name="tunnel_id", desc="Tunnel id from Zero Trust > Networks"),
    ConfigField(
      name="api_token",
      secret=True,
      desc="Token with Cloudflare Tunnel: Edit and DNS: Edit",
    ),
    ConfigField(
      name="zone_id",
      required=False,
      section="advanced",
      desc="Only needed when the token cannot list zones",
    ),
  )
  API_BASE = "https://api.cloudflare.com/client/v4"
  COMMENT_PREFIX = "kelso:"
  # Every tunnel config ends with a catch-all; ingress rules go before it.
  CATCH_ALL = {"service": "http_status:404"}

  def __init__(
    self,
    account_id: str,
    tunnel_id: str,
    api_token: str,
    kelso_domain: str,
    route_address: str,
    zone_id: str = "",
    # A string when it comes from config.toml, where every arg is one.
    timeout: float | str = 30.0,
    kelso_db: KelsoStore | None = None,
  ):
    self.account_id, self.tunnel_id, self._api_token = account_id, tunnel_id, api_token
    self.kelso_domain, self.route_address = kelso_domain, route_address
    self._zone_id = zone_id or None
    self._timeout = float(timeout)
    self._session = requests.Session()
    self._tunnel = f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}"

  def _failure(self, method: str, path: str, resp: requests.Response) -> str:
    try:
      body = resp.json()
    except ValueError:
      return f"Cloudflare {method} {path} returned {resp.status_code}: {resp.reason}"
    errors = (body or {}).get("errors") or []
    detail = "; ".join(
      f"{e.get('code', '?')}: {e.get('message', '')}".strip() for e in errors
    )
    if resp.status_code in (401, 403):
      return (
        f"Cloudflare refused {method} {path} ({resp.status_code}: {detail}). The "
        f"API token needs Account > Cloudflare Tunnel: Edit and Zone > DNS: Edit "
        f"on {self.kelso_domain}"
      )
    return f"Cloudflare {method} {path} returned {resp.status_code}: {detail}"

  def _request(self, method: str, path: str, **kwargs) -> Any:
    if not self._api_token:
      raise RouteProviderError("A Cloudflare API token is required to authenticate")
    headers = {"Authorization": f"Bearer {self._api_token}"}
    try:
      resp = self._session.request(
        method, self.API_BASE + path, headers=headers, timeout=self._timeout, **kwargs
      )
    except requests.RequestException as e:
      raise RouteProviderUnreachable(f"Cloudflare {method} {path} failed: {e}") from e
    body = resp.json() if resp.ok and resp.content else {}
    if not resp.ok or (isinstance(body, dict) and not body.get("success", True)):
      raise RouteProviderError(self._failure(method, path, resp))
    return body.get("result") if isinstance(body, dict) else body

  def zone_id(self) -> str:
    if self._zone_id is None:
      zones = self._request("GET", "/zones", params={"name": self.kelso_domain}) or []
      if not zones:
        raise RouteProviderError(
          f"Cloudflare has no zone {self.kelso_domain!r} on this account; add the "
          f"domain to Cloudflare, or set args.zone_id if the token cannot list zones"
        )
      self._zone_id = str(zones[0]["id"])
    return self._zone_id

  def _rules(self) -> tuple[dict, list[dict]]:
    """The tunnel's config, and its ingress rules less the catch-all."""
    result = self._request("GET", f"{self._tunnel}/configurations") or {}
    config = result.get("config") or {}
    return config, [
      rule for rule in config.get("ingress") or [] if rule.get("hostname")
    ]

  def _write_rules(self, config: dict, rules: list[dict]) -> None:
    config = {**config, "ingress": [*rules, self.CATCH_ALL]}
    self._request("PUT", f"{self._tunnel}/configurations", json={"config": config})

  def _dns_record(self, hostname: str) -> dict | None:
    path = f"/zones/{self.zone_id()}/dns_records"
    records = self._request("GET", path, params={"name": hostname}) or []
    return records[0] if records else None

  def _dns_owner(self, record: dict) -> str | None:
    comment = record.get("comment") or ""
    if comment.startswith(self.COMMENT_PREFIX):
      return comment[len(self.COMMENT_PREFIX) :]
    return None

  def validate(self) -> list[str]:
    try:
      self._request("GET", "/user/tokens/verify")
    except RouteProviderError as e:
      return [str(e)]
    errors: list[str] = []
    try:
      self.zone_id()
    except RouteProviderError as e:
      errors.append(str(e))
    name = f"Cloudflare tunnel {self.tunnel_id}"
    try:
      tunnel = self._request("GET", self._tunnel) or {}
      status = str(tunnel.get("status") or "").lower()
      idle = not status and not tunnel.get("connections")
      if tunnel.get("deleted_at"):
        errors.append(f"{name} is deleted")
      elif status in ("down", "inactive") or idle:
        errors.append(
          f"{name} is {status or 'not connected'}; "
          f"start the connector with `kelso start cloudflared`"
        )
      if tunnel.get("remote_config") is False:
        errors.append(
          f"{name} is locally managed, so it reads a "
          f"config.yml and ignores the ingress rules kelso writes. Recreate it "
          f"in the dashboard (Zero Trust > Networks > Tunnels)"
        )
    except RouteProviderError as e:
      errors.append(f"{name} is not usable: {e}")
    if self.route_address in LOOPBACK_ADDRESSES:
      errors.append(
        f"route_address is {self.route_address!r}, which inside the cloudflared "
        f"container means the container itself. Set it to the adapter carrying "
        f"this host's LAN address, such as eth0"
      )
    return errors

  def register_route(
    self, app: AppID, port: int, subdomain: str, domain: str, scheme: str = "http"
  ):
    hostname = f"{subdomain}.{domain}" if subdomain else domain
    record = self._dns_record(hostname)
    if record is not None and self._dns_owner(record) != app:
      raise refuse_foreign_route(hostname, self._dns_owner(record))
    service = f"{scheme}://{self.route_address}:{port}"
    config, rules = self._rules()
    rules = [rule for rule in rules if rule.get("hostname") != hostname]
    logger.info("routing %s -> %s over tunnel %s", hostname, service, self.tunnel_id)
    self._write_rules(config, [*rules, {"hostname": hostname, "service": service}])
    payload = {
      "type": "CNAME",
      "name": hostname,
      "content": f"{self.tunnel_id}.cfargotunnel.com",
      "proxied": True,
      "comment": f"{self.COMMENT_PREFIX}{app}",
    }
    records = f"/zones/{self.zone_id()}/dns_records"
    if record:
      self._request("PUT", f"{records}/{record['id']}", json=payload)
    else:
      self._request("POST", records, json=payload)

  def unregister_route(self, subdomain: str, domain: str):
    hostname = f"{subdomain}.{domain}" if subdomain else domain
    config, rules = self._rules()
    remaining = [rule for rule in rules if rule.get("hostname") != hostname]
    if len(remaining) != len(rules):
      logger.info("dropping tunnel ingress for %s", hostname)
      self._write_rules(config, remaining)
    record = self._dns_record(hostname)
    if record is None:
      return
    if self._dns_owner(record) is None:
      logger.info("leaving DNS record for %s alone; kelso does not own it", hostname)
      return
    self._request("DELETE", f"/zones/{self.zone_id()}/dns_records/{record['id']}")

  def list_routes(self) -> list[tuple[str, str]]:
    return [
      (subdomain, rule.get("service") or "(no service)")
      for rule in self._rules()[1]
      if (subdomain := self._subdomain(rule["hostname"]))
    ]

  def route_owners(self) -> dict[str, str | None]:
    owners: dict[str, str | None] = {}
    for subdomain, _ in self.list_routes():
      record = self._dns_record(f"{subdomain}.{self.kelso_domain}")
      owners[subdomain] = self._dns_owner(record) if record else None
    return owners


# Every provider kelso can build, keyed by the config `kind` that selects it.
PROVIDERS: dict[str, type[RouteProvider]] = {
  cls.KIND: cls
  for cls in (
    NginxProxyManagerRouteProvider,
    CloudflareTunnelRouteProvider,
    NoopRouteProvider,
  )
}


def get_route_provider(ctx: KelsoCtx, tag: str) -> RouteProvider:
  if tag == NONE_ROUTE_PROVIDER_TAG:
    return NoopRouteProvider(domain=ctx.config.provider_domain(tag))
  conf = ctx.config.route_providers.get(tag)
  if conf is None:
    known = ", ".join(sorted(ctx.config.route_providers))
    raise RouteProviderError(
      f"No route provider tagged {tag!r}; known tags: {known}. "
      f"Add [route_provider.{tag}] to config.toml or pick an existing tag"
    )
  provider = PROVIDERS.get(conf.kind)
  if provider is None:
    expected = ", ".join(repr(kind) for kind in sorted(PROVIDERS))
    raise RouteProviderError(
      f"route_provider.{tag}: unknown kind {conf.kind!r}; expected one of {expected}"
    )
  return provider.from_config(tag, conf, ctx)


DOMAIN_FIELD = ConfigField(
  name="domain",
  desc="Domain routes are published under, e.g. example.com",
)

# Global rather than per-provider, but a provider cannot be written without it.
ADDRESS_FIELD = ConfigField(
  name="route_address",
  desc="This host's IP, or its adapters to follow, e.g. 10.0.0.5 or eth0,wlan0",
)


def secret_ref(tag: str, name: str) -> str:
  return f"route_provider.{tag}.{name}"


def configurable_kinds() -> list[str]:
  return sorted(kind for kind in PROVIDERS if kind != "noop")


def resolve_route_provider(
  tag: str, ctx: KelsoCtx, kind: str = ""
) -> type[RouteProvider]:
  if tag == NONE_ROUTE_PROVIDER_TAG:
    raise ValueError(f"{tag!r} is the built-in no-op provider; pick another tag")
  existing = ctx.config.route_providers.get(tag)
  if existing and kind and kind != existing.kind:
    raise ValueError(
      f"Route provider {tag!r} is already {existing.kind!r}; remove it from "
      f"config.toml before configuring it as {kind!r}"
    )
  resolved = kind or (existing.kind if existing else "")
  if not resolved:
    raise ValueError(f"Route provider {tag!r} is new, so it needs a kind")

  provider = PROVIDERS.get(resolved)
  if provider is None or resolved not in configurable_kinds():
    known = ", ".join(configurable_kinds())
    raise ValueError(
      f"Unknown route provider kind {resolved!r}; expected one of {known}"
    )
  return provider


def route_provider_config_request(
  tag: str, provider: type[RouteProvider], ctx: KelsoCtx
) -> ConfigRequest:
  existing = ctx.config.route_providers.get(tag)
  known = {**(existing.args if existing else {})}
  known["domain"] = existing.domain if existing else None
  known["route_address"] = str(ctx.config.route_address) or None
  fields = tuple(
    replace(
      declared,
      value=None if declared.secret else known.get(declared.name),
      secret_set=bool(
        declared.secret and ctx.kelso_db.get_secret(secret_ref(tag, declared.name))
      ),
    )
    for declared in (DOMAIN_FIELD, ADDRESS_FIELD, *provider.config_fields())
  )
  return ConfigRequest(
    title=f"route provider {tag} ({provider.KIND})",
    fields=fields,
    note=f"Check it afterwards with `kelso route check {tag}`",
  )


def apply_route_provider_config(
  tag: str, provider: type[RouteProvider], values: dict[str, str], ctx: KelsoCtx
) -> list[str]:
  request = route_provider_config_request(tag, provider, ctx)
  values = request.checked(values)
  existing = ctx.config.route_providers.get(tag)
  domain = values.get("domain") or (existing.domain if existing else "")
  if not domain:
    raise ValueError(f"route_provider.{tag} needs a domain")

  written = []
  address = values.get("route_address")
  if address and address != str(ctx.config.route_address):
    set_route_address(ctx, address)
    written.append("route_address")

  args = dict(existing.args) if existing else {}
  for field in request.fields:
    value = values.get(field.name)
    if not value or field.name in ("domain", "route_address"):
      continue
    if field.secret:
      ref = secret_ref(tag, field.name)
      ctx.kelso_db.set_secret(ref, value)
      args[f"{field.name}_secret"] = ref
    else:
      args[field.name] = value
    written.append(field.name)

  if values.get("domain"):
    written.append("domain")
  set_route_provider(ctx, tag, kind=provider.KIND, domain=domain, args=args)
  return written
