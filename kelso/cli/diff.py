import argparse
import json
import re

from kelso.lib.kelso import KelsoCtx
from kelso.lib.views import manifest_diff_view
from kelso.operations.update import update_spec


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "diff", help="Compare a loaded manifest with its source, without updating"
  )
  parser.add_argument("app", metavar="APP")
  parser.add_argument("--json", action="store_true", help="Print changes as JSON")
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app, prefer_loaded=True)
  view = manifest_diff_view(ctx.require_loaded_spec(app), update_spec(app, ctx))
  if args.json:
    print(json.dumps(view, default=str))
  elif view["changes"]:
    print_changes(view)
  else:
    print(
      f"No manifest properties changed for {app}. "
      "Comments, formatting and table order are ignored."
    )


def _value(value: object) -> str:
  return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def format_change(row: dict) -> str:
  path = ".".join(
    key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _value(key) for key in row["path"]
  )
  if "before" not in row:
    return f"+ {path} = {_value(row['after'])}"
  if "after" not in row:
    return f"- {path} = {_value(row['before'])}"
  return f"~ {path} = {_value(row['before'])} → {_value(row['after'])}"


def print_changes(view: dict) -> None:
  print(f"Manifest changes for {view['app']}")
  for row in view["changes"]:
    print(f"  {format_change(row)}")
