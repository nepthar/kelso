"""Routes pushed to a kelso-gw app's admin API carry only `[sign_in.<route>]` metadata,
never secrets: kelso-gw asks kelsod over its sign-in socket when a visitor signs in.
"""

from __future__ import annotations

import logging
import warnings
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import requests
from urllib3.exceptions import InsecureRequestWarning

from kelso.lib.apps import AppID
from kelso.lib.config import GATEWAY_APP, GatewayProviderEntry
from kelso.lib.configflow import ConfigField
from kelso.lib.manifest import (
  DynamicAccounts,
  FixedAccounts,
  HeaderBrowserSignIn,
  SessionBrowserSignIn,
  SignInSpec,
)

from .base import (
  GatewayProvider,
  GatewayProviderError,
  GatewayProviderRefused,
  GatewayProviderUnreachable,
  PublishedRoute,
  RouteSpec,
  refuse_foreign_route,
  route_ip,
)

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

logger = logging.getLogger("kelso.gateways")

API_TOKEN_CONFIG = "api_token"


def gateway_app(conf: GatewayProviderEntry) -> AppID:
  return AppID(conf.args.get("app") or GATEWAY_APP)


def _main_port(app: AppID, ctx: KelsoCtx) -> int | None:
  entry = ctx.kelso_db.list_routes(str(app)).get("main")
  port = entry.get("host_port") if entry else None
  return port if isinstance(port, int) and port > 0 else None


def _sign_in_payload(spec: SignInSpec) -> dict[str, Any]:
  b, c = spec.browser, spec.client
  match b:
    case HeaderBrowserSignIn():
      kind, header_names = "header", list(b.header_names)
    case SessionBrowserSignIn():
      kind, header_names = "session", []
    case None:
      kind, header_names = None, []
  accounts = b.accounts if b else None
  return {
    "kind": kind,
    "header_names": header_names,
    "accounts": list(accounts.names) if isinstance(accounts, FixedAccounts) else [],
    "lists_accounts": isinstance(accounts, DynamicAccounts),
    "open_paths": list(c.open_paths) if c else [],
    "login_paths": list(c.login_paths) if c else [],
    "check": (
      {
        "path": c.check.path,
        "headers": list(c.check.headers),
        "query": list(c.check.query),
      }
      if c and c.check
      else None
    ),
  }


class KelsoGatewayProvider(GatewayProvider):
  KIND = "kelso_gw"
  SUPPORTS_SIGN_IN = True

  @classmethod
  def from_config(
    cls, tag: str, conf: GatewayProviderEntry, ctx: KelsoCtx
  ) -> KelsoGatewayProvider:
    app = gateway_app(conf)
    address = route_ip(ctx)
    host = f"[{address}]" if ":" in address else address
    port = _main_port(app, ctx)
    # A generated secret with no default to fall back on: the store alone,
    # so routes can still be taken down while kelso-gw's manifest is broken.
    store = ctx.existing_app_store(app)
    stored = store.stored_config(API_TOKEN_CONFIG) if store else None
    token = stored.value if stored else None
    return cls(
      tag=tag,
      domain=conf.domain,
      app=app,
      loaded=ctx.is_loaded(app),
      endpoint=f"https://{host}:{port}" if port else "",
      token=token or "",
      route_address=address,
    )

  def __init__(
    self,
    *,
    tag: str,
    domain: str,
    app: AppID,
    loaded: bool,
    endpoint: str,
    token: str,
    route_address: str,
    timeout: float = 5.0,
  ):
    self.tag = tag
    self.domain = domain
    self.app = app
    self.loaded = loaded
    self.endpoint = endpoint.rstrip("/")
    self.token = token
    self.route_address = route_address
    self.timeout = timeout

  def _require_ready(self) -> None:
    if not self.loaded:
      raise GatewayProviderError(
        f"gateway provider {self.tag} sends routes to {self.app}, which is not "
        f"loaded; run `kelso load {self.app}`"
      )
    if not self.endpoint or not self.token:
      raise GatewayProviderError(
        f"{self.app} has no allocated route port or api_token; "
        f"run `kelso load {self.app}`"
      )

  def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    self._require_ready()
    headers = {"Authorization": f"Bearer {self.token}"}
    try:
      with warnings.catch_warnings():
        # The app's certificate is self-signed and unchecked: the call goes to
        # this host's own address, and the token is what the app trusts.
        warnings.simplefilter("ignore", InsecureRequestWarning)
        resp = requests.request(
          method,
          f"{self.endpoint}{path}",
          headers=headers,
          timeout=self.timeout,
          verify=False,
          **kwargs,
        )
    except (requests.ConnectionError, requests.Timeout) as e:
      raise GatewayProviderUnreachable(
        f"{self.app} at {self.endpoint} is not reachable; is it running? ({e})"
      ) from e
    except requests.RequestException as e:
      raise GatewayProviderError(f"{self.app}: request failed: {e}") from e
    try:
      body = resp.json()
    except ValueError:
      body = {}
    if resp.status_code == 409 and path.startswith("/api/routes/"):
      raise refuse_foreign_route(
        body.get("host") or path,
        body.get("owner"),
      )
    if resp.status_code >= 400:
      detail = body.get("error") or resp.text or f"HTTP {resp.status_code}"
      refused = resp.status_code == 400
      kind = GatewayProviderRefused if refused else GatewayProviderError
      raise kind(f"{self.app}: {detail}")
    return body

  def register_route(self, route: RouteSpec):
    payload = {
      "app": str(route.app),
      "name": route.name,
      "desc": route.desc,
      "admin": route.admin,
      "domain": route.domain,
      "address": self.route_address,
      "port": route.port,
      "scheme": route.scheme,
      "sign_in": _sign_in_payload(route.sign_in) if route.sign_in else None,
    }
    self._request("PUT", self._route_path(route.subdomain, route.domain), json=payload)

  def unregister_route(self, subdomain: str, domain: str):
    self._request("DELETE", self._route_path(subdomain, domain))

  # A gateway can serve several domains, so it knows a route by its host name.
  def _route_path(self, subdomain: str, domain: str) -> str:
    return f"/api/routes/{quote(f'{subdomain}.{domain}', safe='')}"

  def _state(self) -> dict[str, Any]:
    return self._request("GET", "/api/routes")

  def _routes(self, data: dict[str, Any]) -> list[dict]:
    return [r for r in data.get("routes", []) if r["domain"] == self.domain]

  def published_routes(self) -> list[PublishedRoute]:
    routes = self._routes(self._state())
    return [
      PublishedRoute(r["subdomain"], f"{r['address']}:{r['port']}", r["app"])
      for r in sorted(routes, key=lambda r: r["subdomain"])
    ]

  def route_owners(self) -> dict[str, str | None]:
    data = self._state()
    owners = {r["subdomain"]: r["app"] for r in self._routes(data)}
    auth = data.get("auth_subdomain")
    if auth and data.get("sign_in_domain") == self.domain:
      owners[auth] = self.app
    return owners

  def recent_requests(self, **filters: str | int | None) -> dict[str, Any]:
    params = {k: v for k, v in filters.items() if v not in (None, "", False)}
    return self._request("GET", "/api/requests", params=params)

  def rules(self) -> dict[str, Any]:
    return self._request("GET", "/api/rules")

  def preview_rule(self, when: dict[str, Any]) -> dict[str, Any]:
    return self._request("POST", "/api/rules/preview", json={"when": when})

  def add_rule(self, when: dict[str, Any], note: str, lasts: str) -> dict[str, Any]:
    payload = {"when": when, "note": note, "lasts": lasts}
    return self._request("POST", "/api/rules", json=payload)

  def end_rule(self, rule_id: str) -> dict[str, Any]:
    return self._request("POST", f"/api/rules/{quote(rule_id, safe='')}/end")

  def validate(self) -> list[str]:
    try:
      data = self._state()
    except GatewayProviderError as e:
      return [str(e)]
    if self.domain not in data.get("domains", []):
      return [
        f"{self.app} does not serve {self.domain!r}; add the domain on its admin "
        "page, under Settings"
      ]
    return []


class KelsoGatewayRemoteProvider(KelsoGatewayProvider):
  KIND = "kelso_gw_remote"
  REQUIRED_ARGS = ("endpoint", "token_secret")

  @classmethod
  def config_fields(cls) -> tuple[ConfigField, ...]:
    return (
      ConfigField(
        name="endpoint",
        desc="The gateway's admin URL, shown on its Settings page with a new token",
      ),
      ConfigField(
        name="token",
        secret=True,
        desc="A token made on the gateway's Settings page, with this host's address",
      ),
    )

  @classmethod
  def from_config(
    cls, tag: str, conf: GatewayProviderEntry, ctx: KelsoCtx
  ) -> KelsoGatewayRemoteProvider:
    args = cls._args(tag, conf)
    return cls(
      tag=tag,
      domain=conf.domain,
      app=AppID(GATEWAY_APP),
      loaded=True,
      endpoint=args["endpoint"],
      token=cls._secret(ctx.kelso_db, args["token_secret"]),
      route_address=route_ip(ctx),
    )
