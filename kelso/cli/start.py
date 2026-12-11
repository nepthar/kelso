import argparse
import logging

from kelso.cli.load import finish, refuse_dev_by_id, review
from kelso.lib.apps import AppID
from kelso.lib.bundle import load_bundle
from kelso.lib.groups import refuse_groups
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import LoadTarget, load_target, start
from kelso.lib.lifecycle.load import refuse_dev_load
from kelso.lib.lifecycle.updown import DEFAULT_WAIT, each, ensure_ready
from kelso.lib.receipt import location_receipt

logger = logging.getLogger("kelso.cli")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "start",
    help="Start apps, loading each first if needed (app id or .klso path)",
    epilog="To start a group, use `kelso up @GROUP`.",
  )
  parser.add_argument(
    "targets",
    nargs="+",
    metavar="APP",
    help=(
      "App ID (e.g. io.example.myapp or myapp) or the path to a .klso "
      "directory or .klso.md file"
    ),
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
    "--human-yes",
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
  refuse_groups(args.targets, "start", "up")
  targets: dict[AppID, LoadTarget] = {}
  for raw in args.targets:
    if args.dev:
      refuse_dev_by_id(raw)
    target = load_target(ctx, raw, force=args.force)
    targets[target.app_id] = target
  batch = len(targets) > 1

  # Every refusal and every card before any app is touched.
  for app, target in targets.items():
    if args.dev:
      refuse_dev_load(target.require_bundle(), ctx)
      if ctx.is_loaded(app) and ctx.dev_source(app) is None:
        raise ValueError(
          f"{app} is already loaded as a copy of its bundle. Load it as a dev app "
          f"with `kelso load --dev {target.bundle}`"
        )
    if not ctx.is_loaded(app):
      spec = load_bundle(target.require_bundle()).app_spec()
      if not review(spec, ctx, human_yes=args.human_yes, batch=batch):
        print("Nothing started.")
        return

  def act(app: AppID) -> None:
    result = start(app, ctx, targets[app].bundle, dev=args.dev)
    if args.wait:
      ensure_ready(app, wait=args.timeout)
    print(location_receipt(result.spec, result.run_data, ctx))

  finish(each(ctx, targets, act, wait=args.timeout), len(targets))
