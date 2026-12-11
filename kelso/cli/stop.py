import argparse

from kelso.cli.load import finish
from kelso.lib.groups import refuse_groups, resolve_targets
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import stop
from kelso.lib.lifecycle.updown import each


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "stop",
    help="Stop apps; each stays stopped, through `kelso up` too, until started",
    epilog="To stop a group for now, use `kelso down @GROUP`; `kelso up` undoes it.",
  )
  parser.add_argument("targets", nargs="+", metavar="APP", help="App IDs to stop")
  parser.set_defaults(func=run, activity="stop")


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  refuse_groups(args.targets, "stop", "down")
  apps = resolve_targets(ctx, args.targets)
  finish(each(ctx, apps, lambda app: stop(app, ctx), reverse=True), len(apps))
