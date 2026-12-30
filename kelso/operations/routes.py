from collections.abc import Mapping

from kelso.lib.apps import AppID
from kelso.lib.config import Config
from kelso.lib.docker import running_apps
from kelso.lib.gateways import (
  GatewayProviderError,
  RouteSpec,
  get_gateway_provider,
  refuse_foreign_route,
  route_ip,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import AppRunData, AssignedRoute, loaded_routes
from kelso.lib.spec import AppSpec
from kelso.operations._common import logger


def assigned_routes(
  spec: AppSpec, routes: Mapping[str, AssignedRoute], config: Config
) -> list[tuple[str, RouteSpec]]:
  assigned = []
  for name, route in routes.items():
    declared = spec.routes[name]
    for tag in route.providers:
      publication = RouteSpec(
        app=spec.app,
        name=name,
        port=route.host_port,
        subdomain=route.subdomain,
        domain=config.provider_domain(tag),
        scheme=route.scheme,
        desc=declared.desc,
        admin=declared.admin,
        sign_in=declared.sign_in,
      )
      assigned.append((tag, publication))
  return assigned


def preflight_app_routes(routes: list[tuple[str, RouteSpec]], ctx: KelsoCtx) -> None:
  owners: dict[str, dict[str, str | None]] = {}
  for tag, route in routes:
    if tag not in owners:
      owners[tag] = get_gateway_provider(ctx, tag).route_owners()
    if route.subdomain in owners[tag] and owners[tag][route.subdomain] != route.app:
      raise refuse_foreign_route(
        f"{route.subdomain}.{route.domain}", owners[tag][route.subdomain]
      )


def refuse_taken_subdomains(run_data: AppRunData, ctx: KelsoCtx) -> None:
  if not run_data.routes:
    return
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


def register_app_routes(routes: list[tuple[str, RouteSpec]], ctx: KelsoCtx) -> None:
  if not routes:
    return
  target = route_ip(ctx)
  for tag, route in routes:
    get_gateway_provider(ctx, tag).register_route(route)
    logger.info(
      "registered route %s via %s: %s.%s -> %s://%s:%d",
      route.name,
      tag,
      route.subdomain,
      route.domain,
      route.scheme,
      target,
      route.port,
    )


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
  published = [(route, tag) for route in routes.values() for tag in route.providers]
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
  with ctx.kelso_lock(f"route remove {subdomain} {tag}"):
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
