from collections.abc import Mapping

from kelso.lib.app_config import unset_config, unset_refusal
from kelso.lib.apps import AppID
from kelso.lib.config import parse_gateway_providers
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
from kelso.lib.options import validate_option
from kelso.lib.spec import AppSpec


def config_spec(app: AppID, ctx: KelsoCtx) -> AppSpec:
  paths = ctx.loaded_paths(app)
  if paths.exists():
    return ctx.require_loaded_spec(app)
  return ctx.bundle_spec(app)


def apply_app_config(
  target: AppID | AppSpec, response: ConfigResponse, ctx: KelsoCtx, *, pin: bool = False
) -> list[str]:
  app = target if isinstance(target, AppID) else target.app
  with ctx.locked(f"config {app}", app):
    spec = config_spec(app, ctx) if isinstance(target, AppID) else target
    store = ctx.write_app_store(spec.app)
    for name in response.unset:
      if refusal := unset_refusal(spec, name):
        raise ValueError(refusal)
    changed = [
      (name, value)
      for name, value in changed_values(app_config_request(spec, ctx), response, pin)
      if name not in response.unset
    ]
    routes = {}
    for name, value in changed:
      if name in spec.config:
        validate_option(name, value)
      elif name.startswith(VOLUME_PREFIX):
        _check_bind(spec, name.removeprefix(VOLUME_PREFIX), value, ctx)
      elif name.startswith(ROUTE_PREFIX):
        route = name.removeprefix(ROUTE_PREFIX)
        routes[route] = parse_gateway_providers(route, value)

    for name, value in changed:
      if name in spec.config:
        store.set_config(name, spec.config[name].secret, value)
      elif name.startswith(VOLUME_PREFIX):
        store.set_bind(name.removeprefix(VOLUME_PREFIX), value)
      elif name.startswith(ROUTE_PREFIX):
        route = name.removeprefix(ROUTE_PREFIX)
        store.set_route_assignment(route, routes[route])
      elif name.startswith(BACKUP_PREFIX):
        volume = name.removeprefix(BACKUP_PREFIX)
        store.set_backup_bulk(volume, value == "on")
      elif name == NETWORK_FIELD:
        store.set_network_mode(None if value == spec.network_mode else value)
    unset = [name for name in response.unset if unset_config(spec, store, name)]
    return [name for name, _ in changed] + unset


def _check_bind(
  spec: AppSpec, volname: str, host_volume_tag: str, ctx: KelsoCtx
) -> None:
  app = spec.app
  vol = spec.volumes[volname]
  host_vol = ctx.config.host_volumes[host_volume_tag]
  if host_vol.readonly and not vol.readonly:
    raise ValueError(
      f"App {app} - host volume {host_volume_tag!r} is readonly, but volume "
      f"{volname} is writable; declare it with readonly = true, or bind to a "
      f"writable host volume"
    )

  if not host_vol.path.exists():
    raise ValueError(
      f"App {app} - host volume {host_volume_tag!r} path does not exist: "
      f"{host_vol.path}. Create it, or point the host volume elsewhere with "
      f"`kelso system host-volume --set {host_volume_tag}=<path>`"
    )

  if host_vol.require_mount and not host_vol.path.is_mount():
    raise ValueError(
      f"App {app} - host volume {host_volume_tag!r} is not mounted at "
      f"{host_vol.path}; mount the share, or clear require_mount on "
      f"[host_volume.{host_volume_tag}]"
    )


def apply_gateway_provider_config(
  tag: str, provider: type[GatewayProvider], response: ConfigResponse, ctx: KelsoCtx
) -> list[str]:
  with ctx.kelso_lock(f"gateway-provider {tag}") as db:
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
        db.set_secret(ref, value)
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
