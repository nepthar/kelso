import argparse
import logging

from kelso.cli.batch import each, finish, resolve_apps
from kelso.cli.load import review
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import update
from kelso.lib.lifecycle.update import update_spec
from kelso.lib.lifecycle.updown import DEFAULT_WAIT
from kelso.lib.lists import listed
from kelso.lib.spec import AppSpec

logger = logging.getLogger("kelso.cli")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "update",
    help="Update apps from where each was loaded from, backing each up first",
  )
  parser.add_argument("targets", nargs="*", metavar="APP", help="App IDs to update")
  parser.add_argument(
    "--all",
    action="store_true",
    help="Update every app that has a new version or image (`kelso list updateable`)",
  )
  parser.add_argument(
    "--no-backup",
    action="store_true",
    help="Update without backing up first, when the backup disk is not there",
  )
  parser.add_argument(
    "--start",
    action="store_true",
    help="Start the app after updating, even if it was stopped",
  )
  parser.add_argument(
    "--timeout",
    type=float,
    default=DEFAULT_WAIT,
    metavar="SECONDS",
    help=f"How long to wait for the app to be healthy (default: {DEFAULT_WAIT})",
  )
  parser.add_argument(
    "--human-yes",
    action="store_true",
    help=(
      "Load although its access card marks something DANGER; the operator "
      "should review it first"
    ),
  )
  parser.set_defaults(func=run, activity="update")


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.all == bool(args.targets):
    raise ValueError("Name the apps to update, or pass --all for every one that can")
  apps = listed(ctx, "updateable") if args.all else resolve_apps(ctx, args.targets)
  if not apps:
    print("Nothing to update.")
    return
  # Every card before any app is touched. A named app whose source cannot be
  # read refuses the lot; under --all it is one failure and the rest go on.
  specs: dict[AppID, AppSpec] = {}
  problems: list[str] = []
  for app in apps:
    try:
      specs[app] = update_spec(app, ctx)
    except ValueError as error:
      if not args.all:
        raise
      problems.append(f"{app}: {error}")
      logger.error("%s: %s", app, error)
  batch = len(apps) > 1
  for spec in specs.values():
    if not review(spec, ctx, human_yes=args.human_yes, batch=batch):
      print("Nothing updated.")
      return

  def act(app: AppID) -> bool:
    result = update(
      app,
      ctx,
      backup=not args.no_backup,
      start_after=args.start,
      wait=args.timeout,
    )
    print(result.summary(app))
    return False

  if specs:
    problems += each(ctx, specs, act)
  finish(problems, len(apps))
