import argparse

from kelso.cli.load import finish, review
from kelso.lib.apps import AppID
from kelso.lib.groups import listed, resolve_apps
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import update
from kelso.lib.lifecycle.update import update_spec
from kelso.lib.lifecycle.updown import DEFAULT_WAIT, each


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
  batch = len(apps) > 1
  # Every card before any app is touched.
  for app in apps:
    if not review(update_spec(app, ctx), ctx, human_yes=args.human_yes, batch=batch):
      print("Nothing updated.")
      return

  def act(app: AppID) -> None:
    result = update(
      app,
      ctx,
      backup=not args.no_backup,
      start_after=args.start,
      wait=args.timeout,
    )
    print(result.summary(app))

  finish(each(ctx, apps, act), len(apps))
