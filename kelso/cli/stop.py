import argparse

from kelso.cli.batch import each, finish, resolve_apps
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import stop
from kelso.lib.lifecycle.run import stoppable


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "stop",
    help="Stop apps; each stays stopped, through `kelso up` too, until started",
    epilog="To stop many apps for now, use `kelso down`; `kelso up` undoes it.",
  )
  parser.add_argument("targets", nargs="+", metavar="APP", help="App IDs to stop")
  parser.set_defaults(func=run, activity="stop")


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = resolve_apps(ctx, args.targets, refuse=stoppable)

  def act(app: AppID) -> bool:
    stop(app, ctx, keep_stopped=True)
    return False

  finish(each(ctx, apps, act, reverse=True), len(apps))
