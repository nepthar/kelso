from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from kelso.lib.apps import AppID
from kelso.lib.config import GatewayProviderEntry
from kelso.lib.configflow import ConfigField
from kelso.lib.manifest import Scheme, SignInSpec
from kelso.lib.route_address import RouteAddressError
from kelso.lib.spec import PRIMARY_ROUTE_NAME
from kelso.lib.store import KelsoStateReader

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

logger = logging.getLogger("kelso.gateways")


@dataclass(frozen=True)
class RouteSpec:
  app: AppID
  port: int
  subdomain: str
  domain: str
  scheme: Scheme = Scheme.HTTP
  name: str = PRIMARY_ROUTE_NAME
  sign_in: SignInSpec | None = None
  desc: str = ""
  admin: bool | None = None  # Manual registrations have no manifest route.


@dataclass(frozen=True)
class PublishedRoute:
  subdomain: str
  destination: str
  app: str | None


class GatewayProviderError(RuntimeError):
  pass


class GatewayProviderUnreachable(GatewayProviderError):
  pass


# The gateway found the request itself wrong and changed nothing.
class GatewayProviderRefused(GatewayProviderError):
  pass


def refuse_foreign_route(domain_name: str, owner: str | None) -> GatewayProviderError:
  owner_desc = f"app {owner!r}" if owner else "a non-Kelso proxy host"
  return GatewayProviderError(
    f"Refusing to replace {domain_name}; it is already owned by {owner_desc}"
  )


def route_ip(ctx: KelsoCtx) -> str:
  try:
    address = ctx.config.route_address.first()
  except RouteAddressError as e:
    raise GatewayProviderError(str(e)) from e
  if not address:
    raise GatewayProviderError(
      "route_address is unset, so routes have nowhere to point"
    )
  return address


class GatewayProvider:
  KIND: str = ""
  REQUIRED_ARGS: tuple[str, ...] = ()
  SUPPORTS_SIGN_IN: bool = False

  @classmethod
  def config_fields(cls) -> tuple[ConfigField, ...]:
    return ()

  @classmethod
  def from_config(
    cls,
    tag: str,
    conf: GatewayProviderEntry,
    ctx: KelsoCtx,
  ) -> GatewayProvider:
    raise NotImplementedError

  @classmethod
  def _args(cls, tag: str, conf: GatewayProviderEntry) -> dict[str, str]:
    missing = [name for name in cls.REQUIRED_ARGS if not conf.args.get(name)]
    if missing:
      raise GatewayProviderError(
        f"gateway_provider.{tag}.args: missing {missing}; needs {cls.REQUIRED_ARGS}"
      )
    return dict(conf.args)

  @staticmethod
  def _secret(kelso_db: KelsoStateReader, ref: str) -> str:
    value = kelso_db.get_secret(ref)
    if not value:
      raise GatewayProviderError(
        f"Missing host secret {ref!r}. Set it with `kelso secret set {ref}`, "
        f"which asks for the value"
      )
    return value

  def register_route(self, route: RouteSpec):
    raise NotImplementedError

  def unregister_route(self, subdomain: str, domain: str):
    raise NotImplementedError

  def published_routes(self) -> list[PublishedRoute]:
    raise NotImplementedError

  def list_routes(self) -> list[tuple[str, str]]:
    return [(r.subdomain, r.destination) for r in self.published_routes()]

  def route_owners(self) -> dict[str, str | None]:
    return {r.subdomain: r.app for r in self.published_routes()}

  def validate(self) -> list[str]:
    raise NotImplementedError


class NoopGatewayProvider(GatewayProvider):
  KIND = "noop"

  @classmethod
  def from_config(
    cls,
    tag: str,
    conf: GatewayProviderEntry,
    ctx: KelsoCtx,
  ) -> NoopGatewayProvider:
    return cls(domain=conf.domain)

  def __init__(self, domain: str = ""):
    self.domain = domain
    self.routes: dict[str, str] = {}
    self.owners: dict[str, str] = {}

  def register_route(self, route: RouteSpec):
    name = f"{route.subdomain}.{route.domain}"
    owner = self.owners.get(route.subdomain)
    if owner is not None and owner != route.app:
      raise refuse_foreign_route(name, owner)
    self.routes[route.subdomain] = f":{route.port}"
    self.owners[route.subdomain] = route.app
    logger.warning(f"Noop gateway provider - {route.app} registered {name}")

  def unregister_route(self, subdomain: str, domain: str):
    route = f"{subdomain}.{domain}"
    logger.debug(f"Noop gateway provider - Unregister {route}")
    self.routes.pop(subdomain, None)
    self.owners.pop(subdomain, None)

  def published_routes(self) -> list[PublishedRoute]:
    return [
      PublishedRoute(name, destination, self.owners.get(name))
      for name, destination in sorted(self.routes.items())
    ]

  def validate(self) -> list[str]:
    return []
