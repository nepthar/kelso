import argparse
import json

from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest_diff import format_change, source_diff_view
from kelso.operations.update import update_bundle


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "diff", help="Compare a loaded manifest with its source, without updating"
  )
  parser.add_argument("app", metavar="APP")
  parser.add_argument("--json", action="store_true", help="Print changes as JSON")
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app, prefer_loaded=True)
  loaded = ctx.require_loaded_spec(app)
  source, incoming = update_bundle(app, ctx)
  view = source_diff_view(loaded, incoming, ctx.loaded_paths(app).manifest_path, source)
  if args.json:
    print(json.dumps(view, default=str))
  elif view["changes"]:
    print_changes(view)
  elif view.get("text_diff"):
    print(view["text_diff"], end="")
  else:
    print(f"No manifest properties changed for {app}.")


def print_changes(view: dict) -> None:
  print(f"Manifest changes for {view['app']}")
  for row in view["changes"]:
    print(f"  {format_change(row)}")
