import argparse

from kelso.cli.load import finish
from kelso.lib.apps import AppID
from kelso.lib.groups import GROUPS_HELP, is_group, members, resolve_targets
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import restart
from kelso.lib.lifecycle.updown import DEFAULT_WAIT, each
from kelso.lib.receipt import published_urls


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "restart",
    help="Stop apps and start them again, applying any config changes",
    epilog=GROUPS_HELP + ". Of a group, only the apps that are running restart.",
  )
  parser.add_argument(
    "targets", nargs="+", metavar="APP|@GROUP", help="App IDs or groups to restart"
  )
  parser.set_defaults(func=run, activity="restart")


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  def act(app: AppID) -> None:
    result = restart(app, ctx)
    print(f"Restarted {app}")
    for url in published_urls(result.spec, result.run_data, ctx):
      print(f"  {url}")

  named = resolve_targets(ctx, [t for t in args.targets if not is_group(t)])
  running = set(members(ctx, "@running"))
  grouped = resolve_targets(ctx, [t for t in args.targets if is_group(t)])
  apps = sorted({*named, *(app for app in grouped if app in running)})
  finish(each(ctx, apps, act, wait=DEFAULT_WAIT), len(apps))
