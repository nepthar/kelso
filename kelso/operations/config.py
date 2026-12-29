from collections.abc import Mapping

from kelso.lib.app_config import unset_config, unset_refusal
from kelso.lib.apps import AppID
from kelso.lib.config_edit import set_gateway_provider, set_route_address
from kelso.lib.configflow import ConfigResponse
from kelso.lib.configflow.app import (
  BACKUP_PREFIX,
  NETWORK_FIELD,
  ROUTE_PREFIX,
  VOLUME_PREFIX,
  app_config_request,
  changed_values,
)
from kelso.lib.configflow.gateway_provider import (
  gateway_provider_config_request,
  secret_ref,
)
from kelso.lib.gateways import GatewayProvider
from kelso.lib.kelso import KelsoCtx
from kelso.lib.net import decide_many
from kelso.lib.spec import AppSpec
from kelso.operations.load import apply_config_sets, assign_route, bind, set_network


def config_spec(app: AppID, ctx: KelsoCtx) -> AppSpec:
  paths = ctx.loaded_paths(app)
  if paths.exists():
    return ctx.require_loaded_spec(app)
  return ctx.bundle_spec(app)


def apply_app_config(
  target: AppID | AppSpec, response: ConfigResponse, ctx: KelsoCtx, *, pin: bool = False
) -> list[str]:
  match target:
    case AppID():
      app, given = target, None
    case _:
      app, given = target.app, target
  with ctx.locked(f"config {app}", app):
    spec = given or config_spec(app, ctx)
    store = ctx.app_store(spec.app)
    for name in response.unset:
      if refusal := unset_refusal(spec, name):
        raise ValueError(refusal)
    changed = [
      (name, value)
      for name, value in changed_values(app_config_request(spec, ctx), response, pin)
      if name not in response.unset
    ]
    apply_config_sets(spec, [(n, v) for n, v in changed if "." not in n], store)
    unset = [name for name in response.unset if unset_config(spec, store, name)]
    for name, value in changed:
      if name.startswith(VOLUME_PREFIX):
        bind(spec, name.removeprefix(VOLUME_PREFIX), value, ctx)
      elif name.startswith(ROUTE_PREFIX):
        assign_route(spec, name.removeprefix(ROUTE_PREFIX), value, ctx)
      elif name.startswith(BACKUP_PREFIX):
        volume = name.removeprefix(BACKUP_PREFIX)
        store.set_backup_bulk(volume, value == "on")
      elif name == NETWORK_FIELD:
        set_network(spec, value, store)
    return [name for name, _ in changed] + unset


def apply_gateway_provider_config(
  tag: str, provider: type[GatewayProvider], response: ConfigResponse, ctx: KelsoCtx
) -> list[str]:
  with ctx.kelso_lock(f"gateway-provider {tag}"):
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


def decide_network(
  ctx: KelsoCtx, app: AppID, decisions: Mapping[str, str | None]
) -> list[str]:
  with ctx.locked(f"net {app}", app):
    return decide_many(ctx.require_loaded_spec(app), decisions, ctx)
