import argparse
import logging
import sys

from kelso.cli.action import cli_action
from kelso.cli.confirm import confirm
from kelso.cli.diff import print_changes
from kelso.lib.access import access_card, format_access_card
from kelso.lib.apps import AppID
from kelso.lib.backup import DEV_BACKUP_NOTE
from kelso.lib.bundle import is_pathlike, load_bundle
from kelso.lib.kelso import KelsoCtx
from kelso.lib.receipt import location_receipt
from kelso.lib.run_layout import AppRunData
from kelso.lib.spec import AppSpec
from kelso.lib.views import manifest_diff_view
from kelso.operations.load import load_source, load_target, refuse_dev_load
from kelso.operations.run import reload_app


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "load",
    help="Load or re-load an app from its bundle, restarting it if running",
  )
  parser.add_argument(
    "app",
    metavar="APP",
    help="App ID (e.g. io.example.myapp or myapp) or path to an app",
  )
  parser.add_argument(
    "--force",
    action="store_true",
    help="Load even though this id was last loaded from somewhere else",
  )
  parser.add_argument(
    "--human-yes",
    action="store_true",
    help=(
      "Skip confirmation after the operator has reviewed manifest changes "
      "and any access marked DANGER"
    ),
  )
  parser.add_argument(
    "--dev",
    action="store_true",
    help=(
      "Load a bundle folder as a dev app: its app folders are linked to the "
      "folder, so edits show without loading again. Needs dev_mode = true in "
      "config.toml"
    ),
  )
  parser.set_defaults(func=run)


def refuse_dev_by_id(raw: str) -> None:
  if not is_pathlike(raw):
    raise ValueError(f"--dev takes the path to a bundle folder, not an app id ({raw})")


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.dev:
    refuse_dev_by_id(args.app)
  target = load_target(ctx, args.app, force=args.force)
  app = target.app_id
  bundle = target.require_bundle()
  if args.dev:
    refuse_dev_load(bundle, ctx)
  was_dev = ctx.dev_source(app) is not None
  if args.dev and not was_dev and ctx.is_loaded(app):
    logging.getLogger("kelso.cli").warning(
      "Switching %s to --dev keeps its data but excludes it from future backups.", app
    )
  spec = load_bundle(bundle).app_spec()
  if not review(spec, ctx, human_yes=args.human_yes):
    print("Nothing loaded.")
    return
  with cli_action(ctx, "load", app=app):
    result = reload_app(app, bundle, ctx, dev=args.dev)
  load = result.load
  print(f"Loaded {app} at {ctx.run_path(app)}")
  print(f"  from {load_source(target, bundle, ctx)}")
  if args.dev:
    print(f"  as a dev app: its app folders are linked to {bundle}, not copied")
    if not result.was_running:
      print(f"  {DEV_BACKUP_NOTE}")
  elif was_dev:
    print("  no longer a dev app: its app folders are now a copy")
  if result.was_running:
    print(location_receipt(load.spec, load.run_data, ctx, heading=f"Restarted {app}"))
  else:
    print(start_hint(app, load.run_data))


def start_hint(app: AppID, run_data: AppRunData) -> str:
  unset = [
    name for name, value in run_data.config_values.items() if value.value is None
  ]
  if not unset:
    return f"Start it with: kelso start {app}"
  secret = [n for n in unset if run_data.config_values[n].config.secret]
  plain = " ".join(f"{name}=<value>" for name in unset if name not in secret)
  commands = [f"kelso config {app} {plain}"] if plain else []
  commands += [f"kelso config {app} {name}=-" for name in secret]
  lines = [f"Set {', '.join(unset)} with:", *(f"  {c}" for c in commands)]
  return "\n".join([*lines, f"Then start it with: kelso start {app}"])


def review(
  spec: AppSpec, ctx: KelsoCtx | None, *, human_yes: bool, batch: bool = False
) -> bool:
  items = access_card(spec, ctx)
  loaded = ctx.readable_spec(spec.app) if ctx is not None else None
  same_access = loaded is not None and access_card(loaded, ctx) == items
  if not same_access or not batch:
    if batch:
      print(f"{spec.app}:")
    heading = (
      "Access has changed - Access Card"
      if loaded and not same_access
      else "Access Card"
    )
    print(format_access_card(items, heading=heading))
  has_changes = False
  if loaded:
    view = manifest_diff_view(loaded, spec)
    if view["changes"]:
      print_changes(view)
      has_changes = True
  if human_yes:
    return True
  if not same_access and any(item.level == "danger" for item in items):
    return confirm(
      f"{spec.app} has access marked DANGER (above). Load it anyway?",
      flag="--human-yes",
    )
  if has_changes and sys.stdin.isatty():
    return confirm(f"Apply these manifest changes to {spec.app}?")
  return True
