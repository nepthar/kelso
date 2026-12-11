import argparse

from kelso.cli.load import finish
from kelso.lib.apps import AppID
from kelso.lib.groups import resolve_apps
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import stop
from kelso.lib.lifecycle.updown import each


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "stop",
    help="Stop apps; each stays stopped, through `kelso up` too, until started",
    epilog="To stop many apps for now, use `kelso down`; `kelso up` undoes it.",
  )
  parser.add_argument("targets", nargs="+", metavar="APP", help="App IDs to stop")
  parser.set_defaults(func=run, activity="stop")


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = resolve_apps(ctx, args.targets)

  def act(app: AppID) -> None:
    stop(app, ctx, keep_stopped=True)

  finish(each(ctx, apps, act, reverse=True), len(apps))
