import argparse
import logging

from kelso.cli.confirm import confirm
from kelso.lib.access import access_card, format_access_card
from kelso.lib.apps import AppID
from kelso.lib.bundle import is_pathlike, load_bundle
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import load_source, load_target, reload_app
from kelso.lib.lifecycle.load import refuse_dev_load
from kelso.lib.receipt import location_receipt
from kelso.lib.run_layout import AppRunData
from kelso.lib.spec import AppSpec

logger = logging.getLogger("kelso.cli")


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
      "Load although its access card marks something DANGER; the operator "
      "should review it first"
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
  parser.set_defaults(func=run, activity="load")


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
  spec = load_bundle(bundle).app_spec()
  if not review(spec, ctx, human_yes=args.human_yes):
    print("Nothing loaded.")
    return
  result = reload_app(app, bundle, ctx, dev=args.dev)
  load = result.load
  for name in load.dropped_volumes:
    logger.warning(
      f"volume {name} is no longer declared in the manifest; "
      f"its link is gone but its data was left in place"
    )
  print(f"Loaded {app} at {ctx.run_path(app)}")
  print(f"  from {load_source(target, bundle, ctx)}")
  if args.dev:
    print(f"  as a dev app: its app folders are linked to {bundle}, not copied")
  elif was_dev:
    print("  no longer a dev app: its app folders are now a copy")
  if result.was_running:
    print(location_receipt(load.spec, load.run_data, ctx, heading=f"Restarted {app}"))
  else:
    print(start_hint(app, load.run_data))


def finish(problems: list[str], apps: int) -> None:
  """End a command that went on past failed apps: exit 1 if any did."""
  if problems:
    logger.error("%d of %d apps failed: see above", len(problems), apps)
    raise SystemExit(1)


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
  """Print spec's access card; ask about DANGER unless it is what is loaded.

  In a batch, a card that matches what is loaded is not printed.
  """
  items = access_card(spec, ctx)
  loaded = _loaded_spec(spec.app, ctx) if ctx is not None else None
  if loaded is not None and access_card(loaded, ctx) == items:
    if not batch:
      print(format_access_card(items))
    return True
  if batch:
    print(f"{spec.app}:")
  heading = "Access Card" if loaded is None else "Access has changed - Access Card"
  print(format_access_card(items, heading=heading))
  if human_yes or not any(item.level == "danger" for item in items):
    return True
  return confirm(
    f"{spec.app} has access marked DANGER (above). Load it anyway?",
    flag="--human-yes",
  )


def _loaded_spec(app: AppID, ctx: KelsoCtx) -> AppSpec | None:
  try:
    return ctx.loaded_spec(app)
  except ValueError:
    # A loaded copy that no longer parses is what loading fixes.
    return None
