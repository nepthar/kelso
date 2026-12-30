import argparse
import logging
from contextlib import nullcontext

from kelso.cli.action import cli_action
from kelso.cli.batch import each, finish, resolve_apps
from kelso.cli.load import review
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lists import listed
from kelso.lib.spec import AppSpec
from kelso.operations.update import update, update_bundle
from kelso.operations.updown import DEFAULT_WAIT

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
      "Skip confirmation after the operator has reviewed manifest changes "
      "and any access marked DANGER"
    ),
  )
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.all == bool(args.targets):
    raise ValueError("Name the apps to update, or pass --all for every one that can")
  apps = listed(ctx, "updateable") if args.all else resolve_apps(ctx, args.targets)
  if not apps:
    print("Nothing to update.")
    return
  # Every card before any app is touched.
  specs: dict[AppID, AppSpec] = {}
  problems: list[str] = []
  for app in apps:
    try:
      _, specs[app] = update_bundle(app, ctx)
    except ValueError as error:
      if not args.all:
        raise
      problems.append(f"{app}: {error}")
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

  with cli_action(ctx, "update", app=apps) if specs else nullcontext():
    for problem in problems:
      logger.error("%s", problem)
    if specs:
      problems += each(ctx, specs, act)
    finish(problems, len(apps))
