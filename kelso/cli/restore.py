import argparse
import sys
from logging import getLogger
from pathlib import Path

from tabulate import tabulate

from kelso.cli.action import cli_action
from kelso.cli.backup import backup_contents
from kelso.cli.confirm import Refused, confirm
from kelso.cli.diff import format_change
from kelso.lib import backup as backups_lib
from kelso.lib.apps import AppID
from kelso.lib.bundle import is_pathlike
from kelso.lib.kelso import KelsoCtx
from kelso.lib.restic import Restic, ResticError
from kelso.lib.util import fmt_size
from kelso.operations.recover import held_apps, recorded_layout, recover
from kelso.operations.restore import (
  RestorePlan,
  RestorePreview,
  latest_pre_restore_id,
  resolve_backup_app,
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
    if target.is_dir() or is_pathlike(args.target):
      _restore_everything(target, ctx, yes=args.yes)
    else:
      _pick_and_restore(args.target, args, ctx)
  else:
    _restore_app(args.target, args.backup, args, ctx)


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
    if layout.differs(ctx) and not yes and not _go_ahead():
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


def _go_ahead() -> bool:
  return confirm("A volume root here points somewhere else. Restore anyway?")


def _pick_and_restore(raw_app: str, args: argparse.Namespace, ctx: KelsoCtx) -> None:
  restic = backups_lib.repository(ctx)
  if not restic.exists():
    raise ValueError("No backups yet. Take one with `kelso backup run`.")
  app = resolve_backup_app(raw_app, ctx, restic)
  available = backups_lib.backups(restic, app)
  if not available:
    raise ValueError(f"No backups of {app}.")

  ordered = list(reversed(available))
  undo_id = latest_pre_restore_id(available)
  interactive = sys.stdin.isatty()
  rows = []
  for index, backup in enumerate(ordered, 1):
    row = (
      backup.id,
      backup.version or "-",
      backup.reason,
      backup.time,
      fmt_size(backup.size),
      backup_contents(backup, is_undo=backup.id == undo_id),
    )
    rows.append((str(index), *row) if interactive else row)

  headers = ["BACKUP", "VERSION", "REASON", "TAKEN", "SIZE", "INCLUDES"]
  if interactive:
    headers = ["#", *headers]
  print(f"Backups of {app} (newest first):")
  print(tabulate(rows, headers=headers, tablefmt="simple", disable_numparse=True))

  if not interactive:
    raise Refused(f"Choose a backup and run `kelso restore {app} <backup>`.")

  by_id = {b.id: b for b in ordered}
  chosen = None
  while chosen is None:
    try:
      answer = input(f"Select backup [1-{len(ordered)}, or Enter to cancel]: ").strip()
    except EOFError:
      answer = ""
    if not answer or answer.lower() in ("q", "quit"):
      print("Nothing restored.")
      return
    if answer in by_id:
      chosen = by_id[answer]
    elif answer.isdigit() and 1 <= int(answer) <= len(ordered):
      chosen = ordered[int(answer) - 1]
    else:
      print(
        f"Enter a number from 1 to {len(ordered)}, a backup id, or press Enter to cancel."
      )

  _execute_restore(app, chosen.id, args, ctx, restic)


def _restore_app(
  raw_app: str, backup_id: str, args: argparse.Namespace, ctx: KelsoCtx
) -> None:
  restic = backups_lib.repository(ctx)
  app = resolve_backup_app(raw_app, ctx, restic)
  _execute_restore(app, backup_id, args, ctx, restic)


def _execute_restore(
  app: AppID,
  backup_id: str,
  args: argparse.Namespace,
  ctx: KelsoCtx,
  restic: Restic,
) -> None:
  plan = restore_plan(app, backup_id, ctx, restic)
  backup_first = not args.no_backup
  if not args.yes and not _confirmed(plan, backup_first, ctx, restic):
    print("Nothing restored.")
    return
  with cli_action(ctx, "restore", app=app):
    result = restore(plan, ctx, restic, backup_first=backup_first)
  print(result.summary())


def _version_line(preview: RestorePreview) -> str:
  if not preview.backup_loaded:
    return (
      f"{preview.current_version} → unloaded" if preview.current_version else "unloaded"
    )
  if preview.current_version and preview.target_version:
    if preview.current_version != preview.target_version:
      return f"{preview.current_version} → {preview.target_version}"
    return f"{preview.target_version} (unchanged)"
  if preview.target_version:
    return f"{preview.target_version} (not currently loaded)"
  return "unknown"


def _volume_line(replaced: tuple[str, ...], kept: tuple[str, ...]) -> str:
  base = ", ".join(replaced) if replaced else "none in backup"
  if kept:
    return f"{base} (kept: {', '.join(kept)})"
  return base


def format_preview(preview: RestorePreview) -> str:
  reason = f", {preview.backup.reason}" if preview.backup.reason else ""
  lines = [
    f"Restore {preview.app_id} from {preview.backup.id} ({preview.backup.time}{reason})",
    "",
  ]
  rows = [
    ("Version", _version_line(preview)),
    (
      "State",
      "stopped"
      if preview.running_count == 0
      else f"running ({preview.running_count} container(s); stop first)",
    ),
    ("Data", _volume_line(preview.data_volumes, preview.kept_data_volumes)),
    ("Bulk", _volume_line(preview.bulk_volumes, preview.kept_bulk_volumes)),
    ("Host folders", "unchanged (temp and logs untouched)"),
    (
      "Configuration",
      "replaced (including secrets)"
      if preview.backup_has_config
      else "missing in backup (cannot restore)",
    ),
    ("Safety backup", preview.safety.note),
  ]
  if preview.mutable_images:
    rows.append(
      (
        "Images",
        f"unpinned ({', '.join(preview.mutable_images)}); "
        "may pull or run a different build than when backed up",
      )
    )
  for label, value in rows:
    lines.append(f"  {label:<16} {value}")

  lines.append("")
  if preview.manifest_diff is not None:
    if preview.manifest_diff["changes"]:
      lines.append("  Manifest changes")
      for change in preview.manifest_diff["changes"]:
        lines.append(f"    {format_change(change)}")
    else:
      lines.append(
        "  Manifest changes  none (comments, formatting and table order are ignored)"
      )
  elif preview.manifest_diff_note:
    lines.append(f"  Manifest changes  {preview.manifest_diff_note}")
  if preview.backup_error and preview.backup_error != preview.manifest_diff_note:
    lines.append(f"  Warning           {preview.backup_error}")
  return "\n".join(lines)


def _confirmed(
  plan: RestorePlan, backup_first: bool, ctx: KelsoCtx, restic: Restic
) -> bool:
  app = plan.app_id
  try:
    preview = restore_preview(
      app, plan.backup.id, ctx, restic, backup_first=backup_first
    )
  except (ResticError, RuntimeError, ValueError) as e:
    logger.warning("Could not build restore preview for %s: %s", plan.backup.id, e)
    print(f"Restoring {app} from backup {plan.backup.id} ({plan.backup.time}).")
  else:
    print(format_preview(preview))
  print("")
  return confirm(f"Restore {app} to {plan.backup.id}?")
