from __future__ import annotations

from typing import TYPE_CHECKING

from kelso.lib.config import NONE_GATEWAY_PROVIDER_TAG
from kelso.lib.config_edit import set_gateway_provider, set_route_address
from kelso.lib.configflow import ConfigField, ConfigRequest, ConfigResponse
from kelso.lib.gateways import PROVIDERS, GatewayProvider

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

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
  return f"gateway_provider.{tag}.{name}"


def configurable_kinds() -> list[str]:
  return sorted(kind for kind in PROVIDERS if kind != "noop")


def resolve_gateway_provider(
  tag: str, ctx: KelsoCtx, kind: str = ""
) -> type[GatewayProvider]:
  if tag == NONE_GATEWAY_PROVIDER_TAG:
    raise ValueError(f"{tag!r} is the built-in no-op provider; pick another tag")
  existing = ctx.config.gateway_providers.get(tag)
  if existing and kind and kind != existing.kind:
    raise ValueError(
      f"Gateway provider {tag!r} is already {existing.kind!r}; remove it from "
      f"config.toml before configuring it as {kind!r}"
    )
  resolved = kind or (existing.kind if existing else "")
  if not resolved:
    raise ValueError(f"Gateway provider {tag!r} is new, so it needs a kind")

  provider = PROVIDERS.get(resolved)
  if provider is None or resolved not in configurable_kinds():
    known = ", ".join(configurable_kinds())
    raise ValueError(
      f"Unknown gateway provider kind {resolved!r}; expected one of {known}"
    )
  return provider


def gateway_provider_config_request(
  tag: str, provider: type[GatewayProvider], ctx: KelsoCtx
) -> ConfigRequest:
  existing = ctx.config.gateway_providers.get(tag)
  fields = []
  for declared in (DOMAIN_FIELD, ADDRESS_FIELD, *provider.config_fields()):
    if declared.name == "domain":
      value = existing.domain if existing else None
    elif declared.name == "route_address":
      value = str(ctx.config.route_address) or None
    elif declared.secret:
      value = None
    else:
      value = existing.args.get(declared.name) if existing else None

    secret_set = bool(
      declared.secret and ctx.kelso_db.get_secret(secret_ref(tag, declared.name))
    )
    fields.append(
      ConfigField(
        name=declared.name,
        value=value,
        default=declared.default,
        secret=declared.secret,
        secret_set=secret_set,
        desc=declared.desc,
        section=declared.section,
        required=declared.required,
      )
    )

  return ConfigRequest(
    title=f"gateway provider {tag} ({provider.KIND})",
    fields=tuple(fields),
    note=f"Check it afterwards with `kelso route check {tag}`",
  )


def apply_gateway_provider_config(
  tag: str, provider: type[GatewayProvider], response: ConfigResponse, ctx: KelsoCtx
) -> list[str]:
  request = gateway_provider_config_request(tag, provider, ctx)
  errors = request.validate(response.values)
  if errors:
    raise ValueError("; ".join(errors))

  existing = ctx.config.gateway_providers.get(tag)
  domain = response.values.get("domain") or (existing.domain if existing else "")
  if not domain:
    raise ValueError(f"gateway_provider.{tag} needs a domain")

  written = []
  address = response.values.get("route_address")
  if address and address != str(ctx.config.route_address):
    set_route_address(ctx, address)
    written.append("route_address")

  args = dict(existing.args) if existing else {}
  for field in request.fields:
    value = response.values.get(field.name)
    if not value or field.name in ("domain", "route_address"):
      continue
    if field.secret:
      ref = secret_ref(tag, field.name)
      ctx.kelso_db.set_secret(ref, value)
      args[f"{field.name}_secret"] = ref
    else:
      args[field.name] = value
    written.append(field.name)

  if response.values.get("domain"):
    written.append("domain")
  set_gateway_provider(ctx, tag, kind=provider.KIND, domain=domain, args=args)
  return written
