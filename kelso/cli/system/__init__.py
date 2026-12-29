import argparse
import sys

from tabulate import tabulate

from kelso.cli.action import cli_action
from kelso.cli.confirm import Refused
from kelso.cli.cron import run_tick
from kelso.cli.kv import parse_kv
from kelso.cli.system import init, service, uninstall, update, volumes
from kelso.lib.kelso import KelsoCtx
from kelso.operations import maintenance
from kelso.operations.recover import held_apps, purge
from kelso.operations.volumes import (
  add_host_volume,
  remove_host_volume,
  set_host_volume,
)

MAINTENANCE = {
  "host-metrics": maintenance.host_metrics,
  "volume-metrics": maintenance.volume_metrics,
  "metrics-rollup": maintenance.rollup,
  "image-check": maintenance.image_check,
  "scheduled-backup": maintenance.scheduled_backup,
}


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "system",
    help="Manage kelso itself: init, service, update, uninstall, host volumes, purge",
  )
  sub = parser.add_subparsers(dest="system_command", required=True)

  purge_cmd = sub.add_parser(
    "purge",
    help="Delete every app, its data and config, so kelso can be restored",
    description="Stops and purges every app: its loaded copy, config, secrets, "
    "volumes and routes, as `kelso rm --purge` does for one. Leaves config.toml, "
    "the recovery phrase, repos, backups/ and the volume roots -- links "
    "included -- as they are, so `kelso restore <backups directory>` can follow.",
  )
  purge_cmd.add_argument("-y", "--yes", action="store_true", help="Do not ask first")
  purge_cmd.set_defaults(func=run_purge)

  hv = sub.add_parser(
    "host-volume",
    help="List, add, change or remove [host_volume] entries in config.toml",
  )
  hv.add_argument("--add", metavar="TAG=PATH", help="Declare a new host volume")
  hv.add_argument(
    "--set", dest="set_", metavar="TAG=PATH", help="Replace an existing one"
  )
  hv.add_argument("--rm", metavar="TAG", help="Remove one")
  hv.add_argument(
    "--readonly",
    action="store_true",
    help="With --add/--set: apps may only mount it read-only",
  )
  hv.add_argument(
    "--require-mount",
    action="store_true",
    help="With --add/--set: refuse to start unless the path is a mount point",
  )
  hv.set_defaults(
    func=run_host_volume,
  )

  cmd = sub.add_parser(
    "cmd",
    help="Run one of kelso's own scheduled jobs now",
    description="Runs one of the jobs kelsod schedules for itself, now, whether "
    "or not it is enabled. `kelso cron` lists them.",
  )
  cmd.add_argument("command", choices=maintenance.BUILTINS, metavar="COMMAND")
  cmd.set_defaults(func=run_cmd)

  for command in (init, service, update, uninstall, volumes):
    command.register(sub)


def run_cmd(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.command == "cron-tick":
    run_tick(args, ctx)
    return
  with cli_action(ctx, args.command):
    MAINTENANCE[args.command](ctx)


def run_host_volume(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  chosen = [flag for flag in (args.add, args.set_, args.rm) if flag]
  if len(chosen) > 1:
    raise ValueError("Use one of --add, --set or --rm at a time")

  if not chosen:
    _list_host_volumes(ctx)
    return

  if not args.rm:
    tag, path = parse_kv(args.add or args.set_, "--add" if args.add else "--set")
  with cli_action(ctx, "host-volume"):
    if args.rm:
      remove_host_volume(ctx, args.rm)
      print(f"Removed host volume {args.rm}")
      return
    change = add_host_volume if args.add else set_host_volume
    change(ctx, tag, path, readonly=args.readonly, require_mount=args.require_mount)
    verb = "Added" if args.add else "Set"
    print(f"{verb} host volume {tag} -> {path}")


def _list_host_volumes(ctx: KelsoCtx) -> None:
  rows = [
    (
      tag,
      str(volume.path),
      "yes" if volume.readonly else "",
      "yes" if volume.require_mount else "",
    )
    for tag, volume in sorted(ctx.config.host_volumes.items())
  ]
  print(
    tabulate(rows, headers=["tag", "path", "readonly", "require_mount"])
    if rows
    else "No host volumes declared."
  )


def run_purge(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = held_apps(ctx)
  if not apps:
    print("No apps to purge; kelso is ready to restore into.")
    return
  if not args.yes:
    if not sys.stdin.isatty():
      raise Refused(
        f"Purge deletes {len(apps)} app(s). There is no terminal to ask on; "
        "pass --yes to go ahead."
      )
    last = ctx.kelso_db.last_backup_run(succeeded=True)
    print(f"This permanently deletes {len(apps)} app(s), with their data and config:")
    for app in apps:
      print(f"  {app}")
    print(
      f"The last backup that succeeded ran {last['time']}."
      if last
      else "Kelso has no backup that succeeded."
    )
    try:
      answer = input("Type purge to delete them: ")
    except EOFError:
      answer = ""
    if answer.strip() != "purge":
      print("Nothing purged.")
      return
  with cli_action(ctx, "purge"):
    for app in purge(ctx):
      print(f"Purged {app}")
  print("Kelso holds no apps now; `kelso restore <backups directory>` can follow.")
