from kelso.lib.apps import AppID
from kelso.lib.config import NONE_GATEWAY_PROVIDER_TAG
from kelso.lib.docker import running_apps
from kelso.lib.gateways import (
  PROVIDERS,
  GatewayProvider,
  GatewayProviderError,
  RouteSpec,
  get_gateway_provider,
  refuse_foreign_route,
  route_ip,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle._common import logger
from kelso.lib.manifest import SignInEntry
from kelso.lib.run_layout import AppRunData, AssignedRoute, loaded_routes


def assigned_routes(
  run_data: AppRunData, ctx: KelsoCtx
) -> list[tuple[str, AssignedRoute, str]]:
  out: list[tuple[str, AssignedRoute, str]] = []
  for route_name, route in run_data.routes.items():
    if not route.providers:
      logger.debug("route %s has no provider assignment; skipping", route_name)
    out.extend((route_name, route, tag) for tag in _published_tags(route))
  return out


def _published_tags(route: AssignedRoute) -> list[str]:
  return [tag for tag in route.providers if tag and tag != NONE_GATEWAY_PROVIDER_TAG]


def preflight_app_routes(run_data: AppRunData, ctx: KelsoCtx) -> None:
  routes = assigned_routes(run_data, ctx)
  if not routes:
    return

  for _, route, tag in routes:
    provider = get_gateway_provider(ctx, tag)
    owners = provider.route_owners()
    subdomain = route.subdomain
    if subdomain not in owners:
      continue
    owner = owners[subdomain]
    if owner == run_data.app:
      continue
    domain = ctx.config.provider_domain(tag)
    raise refuse_foreign_route(f"{subdomain}.{domain}", owner)


def refuse_taken_subdomains(run_data: AppRunData, ctx: KelsoCtx) -> None:
  holders = ctx.kelso_db.subdomain_holders()
  running = running_apps()
  app = run_data.app
  taken: dict[str, list[str]] = {}
  for subdomain in sorted(route.subdomain for route in run_data.routes.values()):
    for other in sorted((holders.get(subdomain, set()) - {app}) & running):
      taken.setdefault(other, []).append(subdomain)
  if taken:
    held = "; ".join(
      f"{other} is running with subdomain{'s' if len(names) > 1 else ''} "
      + ", ".join(names)
      for other, names in taken.items()
    )
    raise ValueError(
      f"{app} cannot start: {held}. Pick another with "
      f"`kelso config {app} subdomain=<label>`"
    )


def register_app_routes(
  run_data: AppRunData, ctx: KelsoCtx, sign_in: SignInEntry | None = None
) -> None:
  routes = assigned_routes(run_data, ctx)
  if not routes:
    return

  target = route_ip(ctx)
  for route_name, route, tag in routes:
    host_port = run_data.routes[route_name].host_port
    if host_port < 0:
      raise GatewayProviderError(
        f"route {route_name!r} has no allocated host port; run `kelso load` first"
      )

    provider = get_gateway_provider(ctx, tag)
    domain = ctx.config.provider_domain(tag)
    provider.register_route(
      RouteSpec(
        app=run_data.app,
        port=host_port,
        subdomain=route.subdomain,
        domain=domain,
        scheme=route.scheme,
        sign_in=sign_in,
      )
    )
    logger.info(
      "registered route %s via %s: %s.%s -> %s://%s:%d",
      route_name,
      tag,
      route.subdomain,
      domain,
      route.scheme,
      target,
      host_port,
    )


def notify_app_started(app: AppID, ctx: KelsoCtx) -> None:
  """Let any gateway provider that cares react to an app starting."""
  for tag, conf in ctx.config.gateway_providers.items():
    cls = PROVIDERS.get(conf.kind)
    if cls is None or cls.on_app_started is GatewayProvider.on_app_started:
      continue
    get_gateway_provider(ctx, tag).on_app_started(app, ctx)


def take_down_routes(app: AppID, ctx: KelsoCtx) -> None:
  try:
    unregister_app_routes(app, ctx)
  except Exception as e:
    logger.error("failed to unregister routes for %s: %s", app, e)


def unregister_app_routes(app: AppID, ctx: KelsoCtx) -> None:
  owners: dict[str, dict[str, str | None]] = {}
  try:
    routes = loaded_routes(app, ctx)
  except TypeError as e:
    logger.error("skipping malformed route records for %s: %s", app, e)
    return
  published = [
    (route, tag) for route in routes.values() for tag in _published_tags(route)
  ]
  for route, tag in published:
    provider = get_gateway_provider(ctx, tag)
    domain = ctx.config.provider_domain(tag)
    if tag not in owners:
      owners[tag] = provider.route_owners()
    if route.subdomain not in owners[tag]:
      logger.warning(
        "route %s of %s: no route found for %s.%s at %s; nothing to remove",
        route.name,
        app,
        route.subdomain,
        domain,
        tag,
      )
      continue
    if owners[tag][route.subdomain] != app:
      logger.warning(
        "route %s of %s: %s.%s at %s belongs to %s now; leaving it alone",
        route.name,
        app,
        route.subdomain,
        domain,
        tag,
        owners[tag][route.subdomain] or "something outside kelso",
      )
      continue
    try:
      provider.unregister_route(route.subdomain, domain)
      logger.info(
        "unregistered route %s via %s: %s.%s",
        route.name,
        tag,
        route.subdomain,
        domain,
      )
    except GatewayProviderError as e:
      logger.error(
        "failed to unregister route %s for %s: %s",
        route.name,
        app,
        e,
      )


def remove_published_route(tag: str, subdomain: str, ctx: KelsoCtx) -> None:
  provider = get_gateway_provider(ctx, tag)
  domain = ctx.config.provider_domain(tag)
  owners = provider.route_owners()
  if subdomain not in owners:
    raise ValueError(f"No route {subdomain}.{domain} at {tag}")
  owner = owners[subdomain]
  if owner is None:
    raise ValueError(
      f"{subdomain}.{domain} at {tag} was not published by kelso; "
      f"remove it in the provider itself"
    )
  provider.unregister_route(subdomain, domain)
  logger.info("removed route %s.%s of %s via %s", subdomain, domain, owner, tag)
