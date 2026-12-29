import argparse

from kelso.cli.action import cli_action
from kelso.cli.batch import each, finish, resolve_apps
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.receipt import published_urls
from kelso.operations.run import refuse_restart, restart
from kelso.operations.updown import DEFAULT_WAIT


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "restart",
    help="Stop apps and start them again, applying any config changes",
  )
  parser.add_argument("targets", nargs="+", metavar="APP", help="App IDs to restart")
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = resolve_apps(ctx, args.targets, refuse=refuse_restart)

  def act(app: AppID) -> bool:
    result = restart(app, ctx)
    print(f"Restarted {app}")
    for url in published_urls(result.spec, result.run_data, ctx):
      print(f"  {url}")
    return True

  with cli_action(ctx, "restart", app=apps[0] if len(apps) == 1 else None):
    finish(each(ctx, apps, act, wait=DEFAULT_WAIT), len(apps))
