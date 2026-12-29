import argparse
import logging

from kelso.cli.action import cli_action
from kelso.cli.batch import each, finish
from kelso.cli.load import refuse_dev_by_id, review
from kelso.lib.apps import AppID
from kelso.lib.bundle import load_bundle
from kelso.lib.kelso import KelsoCtx
from kelso.lib.receipt import location_receipt
from kelso.lib.spec import AppSpec
from kelso.operations.load import LoadTarget, load_target, refuse_dev_load
from kelso.operations.run import start
from kelso.operations.updown import DEFAULT_WAIT, ensure_ready

logger = logging.getLogger("kelso.cli")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "start",
    help="Start apps, loading each first if needed (app id or .klso path)",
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
    help=(
      "How long --wait waits for the app to be healthy, and how long several "
      "apps wait for one run_group to be ready before the next "
      f"(default: {DEFAULT_WAIT})"
    ),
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
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  targets: dict[AppID, LoadTarget] = {}
  for raw in args.targets:
    if args.dev:
      refuse_dev_by_id(raw)
    target = load_target(ctx, raw, force=args.force)
    targets[target.app_id] = target
  batch = len(targets) > 1
  unloaded: dict[AppID, AppSpec] = {}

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
      spec = unloaded[app] = load_bundle(target.require_bundle()).app_spec()
      if not review(spec, ctx, human_yes=args.human_yes, batch=batch):
        print("Nothing started.")
        return

  def act(app: AppID) -> bool:
    result = start(app, ctx, targets[app].bundle, dev=args.dev)
    if args.wait:
      ensure_ready(app, wait=args.timeout)
    print(location_receipt(result.spec, result.run_data, ctx))
    return True

  with cli_action(ctx, "start", app=None if batch else next(iter(targets))):
    problems = each(ctx, targets, act, wait=args.timeout, specs=unloaded)
    finish(problems, len(targets))
