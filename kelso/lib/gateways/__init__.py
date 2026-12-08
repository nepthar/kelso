from __future__ import annotations

from typing import TYPE_CHECKING

from kelso.lib.config import NONE_ROUTE_PROVIDER_TAG

from .base import (
  GatewayProvider,
  NoopRouteProvider,
  RouteProviderError,
  RouteProviderUnreachable,
  RouteSpec,
  refuse_foreign_route,
  route_ip,
)
from .cloudflare import CloudflareTunnelRouteProvider
from .kelso_gateway import KelsoGatewayProvider
from .npm import NginxProxyManagerRouteProvider
from .pangolin import PangolinRouteProvider

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

__all__ = [
  "CloudflareTunnelRouteProvider",
  "GatewayProvider",
  "KelsoGatewayProvider",
  "NginxProxyManagerRouteProvider",
  "NoopRouteProvider",
  "PangolinRouteProvider",
  "RouteProviderError",
  "RouteProviderUnreachable",
  "RouteSpec",
  "get_route_provider",
  "refuse_foreign_route",
  "route_ip",
]

# Every provider kelso can build, keyed by the config `kind` that selects it.
# Adding a provider means adding it here and nowhere else in this module.
PROVIDERS: dict[str, type[GatewayProvider]] = {
  cls.KIND: cls
  for cls in (
    NginxProxyManagerRouteProvider,
    CloudflareTunnelRouteProvider,
    PangolinRouteProvider,
    KelsoGatewayProvider,
    NoopRouteProvider,
  )
}


def get_route_provider(ctx: KelsoCtx, tag: str) -> GatewayProvider:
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
