import argparse

from kelso.cli.action import cli_action
from kelso.cli.batch import each, finish, resolve_apps
from kelso.cli.load import review
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.operations.run import reload_app
from kelso.operations.update import update_bundle
from kelso.operations.updown import DEFAULT_WAIT


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "reload",
    help="Re-load loaded apps from where each was loaded, restarting the running",
  )
  parser.add_argument("targets", nargs="+", metavar="APP", help="App IDs to re-load")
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
  apps = resolve_apps(ctx, args.targets)
  batch = len(apps) > 1
  origins = {}
  # Every card before any app is touched.
  for app in apps:
    origins[app], spec = update_bundle(app, ctx)
    if not review(spec, ctx, human_yes=args.human_yes, batch=batch):
      print("Nothing reloaded.")
      return

  def act(app: AppID) -> bool:
    origin = origins[app]
    dev = ctx.dev_source(app) is not None
    result = reload_app(app, origin, ctx, dev=dev)
    print(f"Reloaded {app} from {origin}")
    if result.was_running:
      print(f"Restarted {app}")
    return result.was_running

  with cli_action(ctx, "reload", app=apps):
    finish(each(ctx, apps, act, wait=DEFAULT_WAIT), len(apps))
