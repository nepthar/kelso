import argparse

from tabulate import tabulate

from kelso.cli.action import cli_action
from kelso.cli.configform import collect
from kelso.lib.apps import AppID
from kelso.lib.config import NONE_GATEWAY_PROVIDER_TAG
from kelso.lib.configflow import EMPTY_CONFIG_RESPONSE
from kelso.lib.configflow.gateway_provider import (
  gateway_provider_config_request,
  resolve_gateway_provider,
)
from kelso.lib.gateways import NoopGatewayProvider, RouteSpec, get_gateway_provider
from kelso.lib.kelso import KelsoCtx
from kelso.operations.config import apply_gateway_provider_config


def register(subparsers) -> None:
  parser = subparsers.add_parser("route", help="Manage routes and gateway providers")
  parser.set_defaults(func=lambda args, ctx: parser.print_help())
  sub = parser.add_subparsers(dest="routes_command")

  check = sub.add_parser("check", help="Validate a configured gateway provider")
  check.add_argument(
    "provider",
    nargs="?",
    help="Provider tag (default: default_gateway_provider)",
  )
  check.set_defaults(func=run_check)

  add = sub.add_parser("add", help="Register a manual route")
  add.add_argument("subdomain", help="Subdomain under the provider domain")
  add.add_argument("port", type=int, help="Host port to forward to")
  add.add_argument(
    "--provider",
    "-p",
    dest="provider",
    help="Provider tag (default: default_gateway_provider)",
  )
  add.set_defaults(func=run_add)

  remove = sub.add_parser("remove", help="Unregister a manual route")
  remove.add_argument("subdomain", help="Subdomain under the provider domain")
  remove.add_argument(
    "--provider",
    "-p",
    dest="provider",
    help="Provider tag (default: default_gateway_provider)",
  )
  remove.set_defaults(func=run_remove)

  add_provider = sub.add_parser(
    "add-provider", help="Configure a gateway provider interactively"
  )
  add_provider.add_argument("tag", help="Tag to file it under in config.toml")
  add_provider.add_argument(
    "--kind",
    default="",
    help="Provider implementation, e.g. cloudflare_tunnel",
  )
  add_provider.set_defaults(func=run_add_provider)

  list_parser = sub.add_parser("list", help="List registered routes")
  list_parser.add_argument(
    "provider",
    nargs="?",
    help="Provider tag (default: default_gateway_provider)",
  )
  list_parser.set_defaults(func=run_list)


def run_add_provider(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("routes add-provider"):
    provider = resolve_gateway_provider(args.tag, ctx, args.kind)
    request = gateway_provider_config_request(args.tag, provider, ctx)
    response = collect(
      request,
      f"have a person run `kelso route add-provider {args.tag}` in a terminal",
    )
    if response == EMPTY_CONFIG_RESPONSE:
      print("No changes")
      return

    with cli_action(ctx, "gateway-provider-add"):
      apply_gateway_provider_config(args.tag, provider, response, ctx)
    print(
      f"Configured gateway provider {args.tag!r}; "
      f"check it with `kelso route check {args.tag}`"
    )


def _resolve_tag(ctx: KelsoCtx, tag: str | None) -> str:
  resolved = tag or ctx.config.default_gateway_provider
  if resolved == NONE_GATEWAY_PROVIDER_TAG:
    raise ValueError(
      f"No gateway provider selected (default is {NONE_GATEWAY_PROVIDER_TAG!r}); "
      f"pass a provider tag or set default_gateway_provider in config.toml"
    )
  if resolved not in ctx.config.gateway_providers:
    known = ", ".join(sorted(ctx.config.gateway_providers))
    raise ValueError(f"No gateway provider tagged {resolved!r}; known tags: {known}")
  return resolved


def _provider(ctx: KelsoCtx, tag: str | None):
  resolved = _resolve_tag(ctx, tag)
  match get_gateway_provider(ctx, resolved):
    case NoopGatewayProvider():
      raise ValueError(f"Gateway provider {resolved!r} is a noop provider")
    case provider:
      return resolved, provider


def run_check(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("routes check"):
    tag, provider = _provider(ctx, args.provider)

    errors = provider.validate()
    if errors:
      lines = "".join(f"\n  - {err}" for err in errors)
      raise ValueError(f"Gateway provider {tag!r} is not usable:{lines}")
    print(f"Gateway provider {tag!r} OK")


def run_add(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("routes add"):
    tag, provider = _provider(ctx, args.provider)
    domain = ctx.config.provider_domain(tag)
    with cli_action(ctx, "route-add"):
      provider.register_route(
        RouteSpec(AppID("manual"), args.port, args.subdomain, domain)
      )
    print(f"Added {args.subdomain}.{domain} -> :{args.port} via {tag}")


def run_remove(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("routes remove"):
    tag, provider = _provider(ctx, args.provider)
    domain = ctx.config.provider_domain(tag)
    with cli_action(ctx, "route-remove"):
      provider.unregister_route(args.subdomain, domain)
    print(f"Removed {args.subdomain}.{domain} via {tag}")


def run_list(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("routes list"):
    tag, provider = _provider(ctx, args.provider)
    routes = provider.list_routes()

    if not routes:
      print("No routes")
      return

    domain = ctx.config.provider_domain(tag)
    rows = [(f"https://{sub}.{domain}", dest) for sub, dest in routes]
    print(tabulate(rows, headers=["URL", "DESTINATION"], tablefmt="simple"))
