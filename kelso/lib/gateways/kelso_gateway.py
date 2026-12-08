from __future__ import annotations

from typing import TYPE_CHECKING

from kelso.lib.config import GatewayProviderEntry

from .base import GatewayProvider, GatewayProviderError

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx


class KelsoGatewayProvider(GatewayProvider):
  """Publishes routes through a kelso-gw app. A stub: the kind exists, and
  using it refuses."""

  KIND = "kelso-gw"

  @classmethod
  def from_config(
    cls, tag: str, conf: GatewayProviderEntry, ctx: KelsoCtx
  ) -> KelsoGatewayProvider:
    raise GatewayProviderError(
      f"gateway_provider.{tag}: kind {cls.KIND!r} is not built yet"
    )
