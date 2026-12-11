import argparse

from kelso.lib.groups import LEVELS
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown

_NOTE = (
  "Apps in run_group always are left alone, and so is an app stopped with "
  "`kelso stop`, until it is started with `kelso start`."
)


def register(subparsers) -> None:
  up = subparsers.add_parser(
    "up",
    help="Start apps up to a level, in run_group order; stops nothing",
    epilog=_NOTE,
  )
  up.add_argument(
    "level",
    nargs="?",
    choices=list(LEVELS),
    default="apps",
    help="How far: services, then network as well, then apps (default: apps)",
  )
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
    help="Stop apps down to a level, in reverse run_group order; starts nothing",
    epilog=_NOTE,
  )
  down.add_argument(
    "level",
    nargs="?",
    choices=list(LEVELS),
    default="services",
    help=(
      "How far: apps, then network as well, then services, which is "
      "everything (default: services)"
    ),
  )
  down.set_defaults(func=run_down, activity="down")


def run_up(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if updown.up(ctx, args.level, wait=args.timeout):
    raise SystemExit(1)


def run_down(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if updown.down(ctx, args.level):
    raise SystemExit(1)
