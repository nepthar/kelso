import argparse

from kelso.cli.load import finish
from kelso.lib.apps import AppID
from kelso.lib.groups import resolve_apps
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import restart
from kelso.lib.lifecycle.updown import DEFAULT_WAIT, each
from kelso.lib.receipt import published_urls


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "restart",
    help="Stop apps and start them again, applying any config changes",
  )
  parser.add_argument("targets", nargs="+", metavar="APP", help="App IDs to restart")
  parser.set_defaults(func=run, activity="restart")


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  def act(app: AppID) -> None:
    result = restart(app, ctx)
    print(f"Restarted {app}")
    for url in published_urls(result.spec, result.run_data, ctx):
      print(f"  {url}")

  apps = resolve_apps(ctx, args.targets)
  finish(each(ctx, apps, act, wait=DEFAULT_WAIT), len(apps))
