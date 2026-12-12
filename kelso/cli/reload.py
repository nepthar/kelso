import argparse
import logging

from kelso.cli.batch import each, finish, resolve_apps
from kelso.cli.load import review
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import reload_app
from kelso.lib.lifecycle.update import update_spec
from kelso.lib.lifecycle.updown import DEFAULT_WAIT

logger = logging.getLogger("kelso.cli")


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
      "Load although an access card marks something DANGER; the operator "
      "should review it first"
    ),
  )
  parser.set_defaults(func=run, activity="reload")


def _refuse_unloaded(app: AppID, ctx: KelsoCtx) -> None:
  if not ctx.is_loaded(app):
    raise ValueError(f"{app} is not loaded; run `kelso load {app}`")


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = resolve_apps(ctx, args.targets, refuse=_refuse_unloaded)
  batch = len(apps) > 1
  # Every card before any app is touched.
  for app in apps:
    if not review(update_spec(app, ctx), ctx, human_yes=args.human_yes, batch=batch):
      print("Nothing reloaded.")
      return

  def act(app: AppID) -> bool:
    origin = ctx.loaded_origin(app)
    assert origin is not None
    dev = ctx.dev_source(app) is not None
    result = reload_app(app, origin, ctx, dev=dev)
    for name in result.load.dropped_volumes:
      logger.warning(
        "volume %s is no longer declared in the manifest; its link is gone "
        "but its data was left in place",
        name,
      )
    print(f"Reloaded {app} from {origin}")
    if result.was_running:
      print(f"Restarted {app}")
    return result.was_running

  finish(each(ctx, apps, act, wait=DEFAULT_WAIT), len(apps))
