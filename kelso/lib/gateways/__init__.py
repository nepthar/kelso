from __future__ import annotations

from typing import TYPE_CHECKING

from kelso.lib.config import NONE_GATEWAY_PROVIDER_TAG

from .base import (
  GatewayProvider,
  GatewayProviderError,
  GatewayProviderUnreachable,
  NoopGatewayProvider,
  RouteSpec,
  refuse_foreign_route,
  route_ip,
)
from .cloudflare import CloudflareTunnelGatewayProvider
from .kelso_gateway import KelsoGatewayProvider, KelsoGatewayRemoteProvider
from .npm import NginxProxyManagerGatewayProvider
from .pangolin import PangolinGatewayProvider

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

__all__ = [
  "CloudflareTunnelGatewayProvider",
  "GatewayProvider",
  "KelsoGatewayProvider",
  "NginxProxyManagerGatewayProvider",
  "NoopGatewayProvider",
  "PangolinGatewayProvider",
  "GatewayProviderError",
  "GatewayProviderUnreachable",
  "RouteSpec",
  "get_gateway_provider",
  "refuse_foreign_route",
  "route_ip",
]

# Every provider kelso can build, keyed by the config `kind` that selects it.
# Adding a provider means adding it here and nowhere else in this module.
PROVIDERS: dict[str, type[GatewayProvider]] = {
  cls.KIND: cls
  for cls in (
    NginxProxyManagerGatewayProvider,
    CloudflareTunnelGatewayProvider,
    PangolinGatewayProvider,
    KelsoGatewayProvider,
    KelsoGatewayRemoteProvider,
    NoopGatewayProvider,
  )
}


def get_gateway_provider(ctx: KelsoCtx, tag: str) -> GatewayProvider:
  if tag == NONE_GATEWAY_PROVIDER_TAG:
    return NoopGatewayProvider(domain=ctx.config.provider_domain(tag))

  conf = ctx.config.gateway_providers.get(tag)
  if conf is None:
    known = ", ".join(sorted(ctx.config.gateway_providers))
    raise GatewayProviderError(
      f"No gateway provider tagged {tag!r}; known tags: {known}. "
      f"Add [gateway_provider.{tag}] to config.toml or pick an existing tag"
    )

  provider = PROVIDERS.get(conf.kind)
  if provider is None:
    expected = ", ".join(repr(kind) for kind in sorted(PROVIDERS))
    raise GatewayProviderError(
      f"gateway_provider.{tag}: unknown kind {conf.kind!r}; expected one of {expected}"
    )

  return provider.from_config(tag, conf, ctx)
