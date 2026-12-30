import argparse

from tabulate import tabulate

from kelso.cli.action import cli_action
from kelso.lib import backup as backups_lib
from kelso.lib.backup import BULK, DATA, MANUAL, Backup
from kelso.lib.kelso import KelsoCtx
from kelso.lib.util import fmt_size
from kelso.operations import backup as backup_ops
from kelso.operations.restore import (
  find_backup,
  latest_pre_restore_id,
  resolve_backup_app,
)

FIRST_BACKUP = """\

************************************************************************
  This is kelso's first backup. It is encrypted, and the only way to
  read it -- here after a disk dies, or on another machine -- is your
  twelve-word recovery phrase. Without it, these backups are noise.

  If it is not in your password manager yet, put it there now:

      kelso secret recovery-phrase
************************************************************************"""


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "backup",
    help="Back up apps and kelso now, list backups, and show where they go",
  )
  parser.set_defaults(func=run_status)
  sub = parser.add_subparsers(dest="backup_command")

  run = sub.add_parser(
    "run", help="Back up named apps or the whole host. Skips development apps."
  )
  run.add_argument("apps", nargs="*", metavar="APP", help="Apps to back up (all)")
  run.set_defaults(func=run_run)

  listing = sub.add_parser("list", help="List backups, of one app or all")
  listing.add_argument("app", nargs="?", metavar="APP")
  listing.set_defaults(func=run_list)

  delete = sub.add_parser("delete", help="Delete one of an app's backups")
  delete.add_argument("app", metavar="APP")
  delete.add_argument("backup", metavar="BACKUP")
  delete.set_defaults(func=run_delete)


def outcome(run: dict) -> str:
  failures = backups_lib.run_failures(run)
  if not failures:
    return "ok"
  if not run["failed"]:
    return "did not finish"
  return f"{len(run['failed'])} failed"


def _scheduled_line(health: backups_lib.BackupHealth) -> str:
  last, ok = health.last_scheduled, health.last_scheduled_ok
  if last is None:
    return "none yet"
  line = f"{last['time']}, {outcome(last)}"
  if health.scheduled_failures:
    line += f"; last ok {ok['time']}" if ok else "; none ok yet"
  return line


def run_status(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  config = ctx.config
  keep = config.backup.keep
  health = backups_lib.backup_health(ctx)
  if health.destination is None:
    where = f"unavailable: {health.problem}"
  else:
    where = str(health.destination)
    if config.backups_root.is_symlink():
      where += f" (through {config.backups_root})"
  if health.paused:
    schedule = "paused by dev_mode"
  elif health.schedule is None:
    schedule = "none"
  else:
    assert health.next_at is not None
    schedule = f"{health.schedule}, next {backups_lib.stamp(health.next_at)}"
    if health.overdue:
      schedule += " (overdue)"
  last = health.last_run
  rows = [
    ("Kelso id", ctx.kelso_id()),
    ("Backups to", where),
    ("Schedule", schedule),
    (
      "Keep",
      f"{keep.daily} daily, {keep.weekly} weekly, {keep.monthly} monthly, "
      f"{keep.manual} manual",
    ),
    (
      "Last run",
      "never" if last is None else f"{last['time']}, {last['reason']}, {outcome(last)}",
    ),
  ]
  if health.schedule is not None:
    rows.append(("Last scheduled", _scheduled_line(health)))
  print(tabulate(rows, tablefmt="plain"))
  failures = backups_lib.run_failures(last) if last else []
  if last != health.last_scheduled:
    failures += [f"scheduled: {f}" for f in health.scheduled_failures]
  for failure in failures:
    print(f"  failed: {failure}")


def run_run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = [ctx.resolve_app_id(name) for name in args.apps] or None
  with cli_action(ctx, "backup", app=apps):
    result = backup_ops.run_backups(ctx, reason=MANUAL, apps=apps)
    backup_ops.report_backup(result, emit=print, first_backup=FIRST_BACKUP)


def backup_contents(backup: Backup, *, is_undo: bool = False) -> str:
  parts: list[str] = []
  data = backup.volumes(DATA)
  bulk = backup.volumes(BULK)
  if data:
    parts.append(", ".join(data))
  if bulk:
    parts.append(f"bulk: {', '.join(bulk)}")
  if not backup.has_bundle:
    parts.append("unloaded")
  if not backup.has_config:
    parts.append("no config")
  if is_undo:
    parts.append("latest undo")
  return "; ".join(parts) or "-"


def _rows(found: list[Backup]) -> list[tuple[str, ...]]:
  undo_by_app: dict[str, str | None] = {}
  by_app: dict[str, list[Backup]] = {}
  for b in found:
    by_app.setdefault(str(b.app), []).append(b)
  for app_id, group in by_app.items():
    undo_by_app[app_id] = latest_pre_restore_id(group)
  return [
    (
      b.id,
      str(b.app),
      b.version or "-",
      b.reason,
      b.time,
      fmt_size(b.size),
      backup_contents(b, is_undo=undo_by_app.get(str(b.app)) == b.id),
    )
    for b in reversed(found)
  ]


def run_list(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  restic = backups_lib.repository(ctx)
  if not restic.exists():
    print("No backups yet. Take one with `kelso backup run`.")
    return
  app = resolve_backup_app(args.app, ctx, restic) if args.app else None
  found = backups_lib.backups(restic, app)
  if not found:
    print(f"No backups of {app}." if app else "No backups yet.")
    return
  print(
    tabulate(
      _rows(found),
      headers=["BACKUP", "APP", "VERSION", "REASON", "TAKEN", "SIZE", "INCLUDES"],
      tablefmt="simple",
      disable_numparse=True,
    )
  )


def run_delete(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  restic = backups_lib.repository(ctx)
  app = resolve_backup_app(args.app, ctx, restic)
  found = find_backup(app, args.backup, restic)
  with cli_action(ctx, "delete-backup", app=app):
    backups_lib.delete(restic, found)
  print(f"Deleted backup {found.id} of {found.app}")
