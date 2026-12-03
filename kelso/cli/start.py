import argparse
import logging

from kelso.cli.load import refuse_dev_by_id, review
from kelso.lib.bundle import load_bundle
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import load_target, start
from kelso.lib.lifecycle.load import refuse_dev_load
from kelso.lib.lifecycle.updown import DEFAULT_WAIT, ensure_ready
from kelso.lib.receipt import location_receipt

logger = logging.getLogger("kelso.cli")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "start",
    help="Start an app, loading it first if needed (accepts app id or .klso path)",
  )
  parser.add_argument(
    "app",
    metavar="APP",
    help="App ID (e.g. io.example.myapp or myapp) or path to a .klso directory or .klso.md file",
  )
  parser.add_argument(
    "--force",
    action="store_true",
    help="Start even though this id was last loaded from somewhere else",
  )
  parser.add_argument(
    "--wait",
    action="store_true",
    help="Wait for the app to be healthy before exiting",
  )
  parser.add_argument(
    "--timeout",
    type=float,
    default=DEFAULT_WAIT,
    metavar="SECONDS",
    help=f"How long --wait waits for the app to be healthy (default: {DEFAULT_WAIT})",
  )
  parser.add_argument(
    "--accept-danger",
    action="store_true",
    help=(
      "Load although its access card marks something DANGER; the operator "
      "should review it first"
    ),
  )
  parser.add_argument(
    "--dev",
    action="store_true",
    help=("When this loads the app, load it as a dev app, as `kelso load --dev` does"),
  )
  parser.set_defaults(func=run, activity="start")


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.dev:
    refuse_dev_by_id(args.app)
  target = load_target(ctx, args.app, force=args.force)
  app = target.app_id
  if args.dev:
    refuse_dev_load(target.require_bundle(), ctx)
    if ctx.is_loaded(app) and ctx.dev_source(app) is None:
      raise ValueError(
        f"{app} is already loaded as a copy of its bundle. Load it as a dev app "
        f"with `kelso load --dev {args.app}`"
      )
  if not ctx.is_loaded(app):
    spec = load_bundle(target.require_bundle()).app_spec()
    if not review(spec, ctx, accept_danger=args.accept_danger):
      print("Nothing started.")
      return

  result = start(app, ctx, target.bundle, dev=args.dev)
  if args.wait:
    ensure_ready(app, wait=args.timeout)
  print(location_receipt(result.spec, result.run_data, ctx))
