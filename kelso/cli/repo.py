import argparse
from datetime import datetime
from pathlib import Path

from tabulate import tabulate

from kelso.cli.action import cli_action
from kelso.lib.app_inventory import CatalogEntry
from kelso.lib.apps import AppID, read_app_statuses
from kelso.lib.bundle import load_bundle
from kelso.lib.kelso import KelsoCtx
from kelso.lib.repo import USAGE
from kelso.operations import repo as repo_ops


def register(subparsers) -> None:
  parser = subparsers.add_parser("repo", help="Manage the repos apps come from")
  sub = parser.add_subparsers(dest="repo_command", required=True)

  add = sub.add_parser("add", help="Add a repo of apps", description=USAGE)
  add.add_argument("location", help="A github:// url, or a directory on this machine")
  add.add_argument(
    "--name", default="", help="Name it something other than the default"
  )
  add.set_defaults(func=_add)

  update = sub.add_parser("update", help="Bring mirrored repos up to the remote")
  update.add_argument("name", nargs="?", default="", help="One repo, or all of them")
  update.set_defaults(func=_update)

  remove = sub.add_parser("remove", help="Drop a repo and its mirrored copy")
  remove.add_argument("name", help="Repo to remove")
  remove.set_defaults(func=_remove)

  listing = sub.add_parser("list", help="Show configured repos and their apps")
  listing.set_defaults(func=_list)


def _add(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with cli_action(ctx, "repo-add"):
    result = repo_ops.add(ctx, args.location, name=args.name)
    print(result.summary())


def _update(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with cli_action(ctx, "repo-update"):
    results = repo_ops.update(ctx, args.name)
    print(repo_ops.update_summary(results))


def _remove(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with cli_action(ctx, "repo-remove"):
    print(repo_ops.remove(ctx, args.name))


def _list(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("repo list"):
    catalog = ctx.inventory.catalog
    loaded = ctx.inventory.loaded
    actions = read_app_statuses(ctx)
    origins = ctx.inventory.origins

    blocks = []
    for name, repo in ctx.config.repos.items():
      entries = [e for e in catalog if e.repo == name]
      state = ctx.kelso_db.get_repo_state(name) if repo.mirrored else None
      at = f" {state['sha'][:8]}" if state else ""
      header = f"Repo: {name} {len(entries)} apps {repo.describe()}{at}"
      block = f"{header}\n{'=' * len(header)}"
      if entries:
        rows = [
          (
            e.app_id,
            _status(e, loaded, origins, actions),
            _version(e),
            _relative(e.path, repo.path),
          )
          for e in entries
        ]
        block += "\n" + tabulate(
          rows,
          headers=["APP_ID", "STATUS", "VERSION", "PATH"],
          tablefmt="simple",
          disable_numparse=True,
        )
      blocks.append(block)
    print("\n\n".join(blocks))


def _version(entry: CatalogEntry) -> str:
  try:
    return load_bundle(entry.path).app_spec().version
  except ValueError:
    return "invalid"


def _relative(path: Path, root: Path) -> str:
  return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)


def _status(
  entry: CatalogEntry,
  loaded: frozenset[AppID],
  origins: dict[AppID, Path | None],
  actions: dict[str, tuple[datetime, str]],
) -> str:
  if entry.app_id not in loaded:
    return "-"

  origin = origins.get(entry.app_id)
  if origin is not None and origin != entry.path:
    return "-"

  action = actions.get(entry.app_id)
  return action[1] if action else "loaded"
