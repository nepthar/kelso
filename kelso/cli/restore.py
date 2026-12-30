import argparse
import sys
from logging import getLogger
from pathlib import Path

from tabulate import tabulate

from kelso.cli.action import cli_action
from kelso.cli.backup import backup_table
from kelso.cli.confirm import Refused, confirm
from kelso.lib import backup as backups_lib
from kelso.lib.apps import AppID
from kelso.lib.backup import Backup, resolve_app_backups
from kelso.lib.bundle import is_pathlike
from kelso.lib.kelso import KelsoCtx
from kelso.lib.restic import Restic, ResticError
from kelso.operations._common import require_stopped
from kelso.operations.recover import held_apps, recorded_layout, recover
from kelso.operations.restore import (
  RestorePlan,
  restore,
  restore_plan,
  restore_preview,
)

logger = getLogger("kelso.cli.restore")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "restore",
    help="Restore one app from a backup, or all of kelso from a backups directory",
    description="`kelso restore <app>` lists an app's backups and lets you pick "
    "one. `kelso restore <app> <backup>` puts one app back as a backup holds it. "
    "`kelso restore <path>` restores kelso's state and every app from the "
    "backups at <path>, onto a kelso that holds no app yet: the second step "
    "after `kelso system init --with-phrase`.",
  )
  parser.add_argument(
    "target", metavar="APP|PATH", help="An app id, or a backups directory"
  )
  parser.add_argument(
    "backup", nargs="?", metavar="BACKUP", help="With an app: the backup's id"
  )
  parser.add_argument("-y", "--yes", action="store_true", help="Do not ask first")
  parser.add_argument(
    "--no-backup",
    action="store_true",
    help="With an app: do not back up what is there now before overwriting it",
  )
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.backup is None:
    target = Path(args.target).expanduser()
    if is_pathlike(args.target) or (target / "config").is_file():
      _restore_everything(target, ctx, yes=args.yes)
      return

  restic = backups_lib.repository(ctx)
  backup_id = args.backup
  if backup_id is None and not restic.exists():
    raise ValueError("No backups yet. Take one with `kelso backup run`.")
  app, available = resolve_app_backups(args.target, ctx, restic)
  if backup_id is None:
    backup_id = _pick_backup(app, available)
    if backup_id is None:
      return
  plan = restore_plan(app, backup_id, available)
  require_stopped(app, ctx)
  backup_first = not args.no_backup
  if not args.yes and not _confirmed(plan, backup_first, ctx, restic):
    print("Nothing restored.")
    return
  with cli_action(ctx, "restore", app=app):
    result = restore(plan, ctx, restic, backup_first=backup_first)
  print(result.summary())


def _restore_everything(path: Path, ctx: KelsoCtx, *, yes: bool) -> None:
  if not path.is_dir():
    raise ValueError(
      f"{path} is not a directory. Restore one app with "
      f"`kelso restore <app> <backup>`, or all of kelso with "
      f"`kelso restore <backups directory>`."
    )
  # Before anything is restored, while re-linking a volume root is still free.
  layout = None if held_apps(ctx) else recorded_layout(ctx, path)
  if layout is not None:
    _show_layout(layout, ctx)
    if (
      layout.differs(ctx)
      and not yes
      and not confirm("A volume root here points somewhere else. Restore anyway?")
    ):
      print("Nothing restored. Re-link what should move, then restore again.")
      return
  # Restore's progress goes to stderr; the layout belongs before it.
  sys.stdout.flush()
  own = path.resolve() == ctx.config.backups_root.resolve()
  was = ctx.kelso_id()
  with cli_action(ctx, "restore"):
    result = recover(ctx, path)
    print(f"Restored kelso {result.kelso_id}'s configuration and state")
    if result.kelso_id != was:
      print(
        f"Warning: this was kelso {was}; it is now {result.kelso_id}, the kelso "
        f"the backups came from. Its apps see the new ${{klso.kelso_id}}."
      )
    for name in result.mirrored:
      print(f"Fetched repo {name}")
    for app in result.restored:
      print(f"Restored {app}")
    for failure in result.unmirrored:
      print(f"Could not fetch repo {failure}; `kelso repo update` tries again.")
    if own:
      print(f"New backups keep going to {path.resolve()}.")
    elif result.linked:
      print(f"backups/ now points at {path.resolve()}; new backups go there too.")
    else:
      print(
        f"backups/ was left as it is, so new backups do not go to {path}. Link it "
        f"there if they should."
      )
    print(
      "\nApps are stopped. Check config.toml's host volumes and route_address for "
      "this machine (`kelso doctor` reports paths that are not there), "
      "then start them with `kelso up`."
    )
    if result.failed:
      raise ValueError(
        f"{len(result.failed)} app(s) could not be restored:\n"
        + "\n".join(f"  {failure}" for failure in result.failed)
      )


def _show_layout(layout, ctx: KelsoCtx) -> None:
  print(f"When the backup was taken ({layout.taken}), at {layout.kelso_root}:")
  rows = [
    (
      change.name,
      change.then or "(a directory in the root)",
      "same here"
      if change.then == change.now
      else (change.now or "(a directory here)"),
    )
    for change in layout.compared(ctx)
  ]
  print(tabulate(rows, headers=["PATH", "POINTED AT", "HERE"], tablefmt="simple"))
  print("")


def _pick_backup(app: AppID, available: list[Backup]) -> str | None:
  if not available:
    raise ValueError(f"No backups of {app}.")

  interactive = sys.stdin.isatty()
  print(f"Backups of {app} (newest first):")
  print(backup_table(available, show_app=False, numbered=interactive))

  if not interactive:
    raise Refused(f"Choose a backup and run `kelso restore {app} <backup>`.")

  ids = [b.id for b in reversed(available)]
  while True:
    try:
      answer = input(f"Select backup [1-{len(ids)}, or Enter to cancel]: ").strip()
    except EOFError:
      answer = ""
    if not answer or answer.lower() in ("q", "quit"):
      print("Nothing restored.")
      return None
    if answer in ids:
      return answer
    if answer.isdigit() and 1 <= int(answer) <= len(ids):
      return ids[int(answer) - 1]
    print(
      f"Enter a number from 1 to {len(ids)}, a backup id, or press Enter to cancel."
    )


def _confirmed(
  plan: RestorePlan, backup_first: bool, ctx: KelsoCtx, restic: Restic
) -> bool:
  app = plan.backup.app
  try:
    preview = restore_preview(plan, ctx, restic, backup_first=backup_first)
  except (ResticError, RuntimeError, ValueError) as e:
    logger.warning("Could not build restore preview for %s: %s", plan.backup.id, e)
    print(f"Restoring {app} from backup {plan.backup.id} ({plan.backup.time}).")
  else:
    print(preview.format())
    if preview.blockers:
      raise ValueError(
        f"Cannot restore {app}; nothing was changed. {' '.join(preview.blockers)}"
      )
  print("")
  return confirm(f"Restore {app} to {plan.backup.id}?")
