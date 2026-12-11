import argparse

from kelso.lib.groups import GROUPS_HELP, members
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown


def register(subparsers) -> None:
  up = subparsers.add_parser(
    "up",
    help="Start apps in run_group order; stops nothing",
    epilog=GROUPS_HELP,
  )
  _group(up)
  up.add_argument(
    "--timeout",
    type=float,
    default=updown.DEFAULT_WAIT,
    metavar="SECONDS",
    help=(
      f"How long to wait for a run_group to be ready (default: {updown.DEFAULT_WAIT})"
    ),
  )
  up.set_defaults(func=run_up, activity="up")

  down = subparsers.add_parser(
    "down",
    help="Stop apps in reverse run_group order; starts nothing",
    epilog=GROUPS_HELP,
  )
  _group(down)
  down.set_defaults(func=run_down, activity="down")


def _group(parser: argparse.ArgumentParser) -> None:
  parser.add_argument(
    "group",
    nargs="?",
    metavar="@GROUP",
    help=(
      "Only the apps in this group (default: every loaded app). Apps in "
      "run_group always are left alone either way"
    ),
  )


def run_up(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = members(ctx, args.group) if args.group else None
  if updown.up(ctx, apps, wait=args.timeout):
    raise SystemExit(1)


def run_down(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = members(ctx, args.group) if args.group else None
  if updown.down(ctx, apps):
    raise SystemExit(1)
