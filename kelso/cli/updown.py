import argparse

from kelso.cli.action import cli_action
from kelso.lib.kelso import KelsoCtx
from kelso.lib.options import APPS, SERVICES
from kelso.operations import updown

_NOTE = (
  "Apps in run_group always are left alone, and so is an app stopped with "
  "`kelso stop`, until it is started with `kelso start`."
)


def register(subparsers) -> None:
  up = subparsers.add_parser(
    "up",
    help="Start everything, or only the services, in run_group order; stops nothing",
    epilog=_NOTE,
  )
  up.add_argument(
    "which",
    nargs="?",
    choices=[SERVICES, APPS],
    default=APPS,
    help="services: only the services. apps: everything (the default)",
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
  up.set_defaults(func=run_up)

  down = subparsers.add_parser(
    "down",
    help="Stop everything, or only the apps, in reverse run_group order; starts nothing",
    epilog=_NOTE,
  )
  down.add_argument(
    "which",
    nargs="?",
    choices=[APPS, SERVICES],
    default=SERVICES,
    help="apps: only the apps. services: everything (the default)",
  )
  down.set_defaults(func=run_down)


def run_up(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with cli_action(ctx, "up"):
    if updown.up(ctx, args.which, wait=args.timeout):
      raise SystemExit(1)


def run_down(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with cli_action(ctx, "down"):
    if updown.down(ctx, args.which):
      raise SystemExit(1)
