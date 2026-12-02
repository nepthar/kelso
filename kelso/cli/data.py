"""Commands for what kelso keeps: backups, restores, secrets and repos."""

import logging
import sys
from pathlib import Path

from kelso.cli.base import (
  RAW,
  arg,
  command,
  confirm,
  flag,
  group,
  read_secret,
  show_phrase,
  table,
)
from kelso.lib import backup as backups_lib
from kelso.lib import recovery
from kelso.lib import repo as repo_lib
from kelso.lib.apps import AppID, read_app_actions
from kelso.lib.backup import MANUAL, PRE_RESTORE
from kelso.lib.bundle import CatalogEntry, load_bundle
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import RestorePlan, find_backup, restore, restore_plan
from kelso.lib.lifecycle.remove import held_apps, recorded_layout, recover
from kelso.lib.rekey import rekey
from kelso.lib.util import fmt_size

logger = logging.getLogger("kelso.cli")

FIRST_BACKUP = """\

************************************************************************
  This is kelso's first backup. It is encrypted, and the only way to
  read it -- here after a disk dies, or on another machine -- is your
  twelve-word recovery phrase. Without it, these backups are noise.

  If it is not in your password manager yet, put it there now:

      kelso secret recovery-phrase
************************************************************************"""


def _failures(count: str, failed: list[str]) -> ValueError:
  return ValueError(f"{count}:\n" + "\n".join(f"  {failure}" for failure in failed))


@command("backup", "Back up apps and kelso now, list backups, and show where they go")
def backup_status(args, ctx: KelsoCtx) -> None:
  config = ctx.config
  keep, root = config.backup.keep, config.backups_root
  try:
    where = str(backups_lib.destination(ctx))
    if root.is_symlink():
      where += f" (through {root})"
  except ValueError as e:
    where = f"unavailable: {e}"
  last = ctx.kelso_db.last_backup_run()
  last_line = "never"
  if last is not None:
    outcome = f"{len(last['failed'])} failed" if last["failed"] else "ok"
    last_line = f"{last['time']}, {last['reason']}, {outcome}"
  kept = f"{keep.daily} daily, {keep.weekly} weekly, {keep.monthly} monthly, "
  rows = [
    ("Kelso id", ctx.kelso_db.kelso_id()),
    ("Backups to", where),
    ("Schedule", config.backup.schedule or "none"),
    ("Keep", f"{kept}{keep.manual} manual"),
    ("Last run", last_line),
  ]
  print(table(rows, tablefmt="plain"))
  for failure in last["failed"] if last else ():
    print(f"  failed: {failure}")


@command(
  "backup run",
  "Back up now: the apps named, or everything",
  arg("apps", nargs="*", metavar="APP", help="Apps to back up (all)"),
  activity="backup",
)
def backup_run(args, ctx: KelsoCtx) -> None:
  apps = [ctx.resolve_app_id(name) for name in args.apps] or None
  result = backups_lib.run_backups(ctx, reason=MANUAL, apps=apps)
  for app in result.backed_up:
    print(f"Backed up {app}")
  if apps is None and not any("state" in f for f in result.failed):
    print("Backed up kelso's own state")
  print(f"Backup {result.run}")
  if result.created:
    print(FIRST_BACKUP)
  if result.failed:
    raise _failures(f"{len(result.failed)} could not be backed up", result.failed)


@command(
  "backup list", "List backups, of one app or all", arg("app", nargs="?", metavar="APP")
)
def backup_list(args, ctx: KelsoCtx) -> None:
  restic = backups_lib.repository(ctx)
  if not restic.exists():
    print("No backups yet. Take one with `kelso backup run`.")
    return
  app = AppID(args.app) if args.app else None
  found = backups_lib.backups(restic, app)
  if not found:
    print(f"No backups of {app}." if app else "No backups yet.")
    return
  rows = [
    (b.id, str(b.app), b.version or "-", b.reason, b.time, fmt_size(b.size))
    for b in reversed(found)
  ]
  headers = ["BACKUP", "APP", "VERSION", "REASON", "TAKEN", "SIZE"]
  print(table(rows, headers, disable_numparse=True))


@command(
  "backup delete",
  "Delete one of an app's backups",
  arg("app", metavar="APP"),
  arg("backup", metavar="BACKUP"),
  activity="delete-backup",
)
def backup_delete(args, ctx: KelsoCtx) -> None:
  restic = backups_lib.repository(ctx)
  found = find_backup(AppID(args.app), args.backup, restic)
  backups_lib.delete(restic, found)
  print(f"Deleted backup {found.id} of {found.app}")


@command(
  "restore",
  "Restore one app from a backup, or all of kelso from a backups directory",
  arg("target", metavar="APP|PATH", help="An app id, or a backups directory"),
  arg("backup", nargs="?", metavar="BACKUP", help="With an app: the backup's id"),
  flag("-y", "--yes", help="Do not ask first"),
  flag(
    "--no-backup",
    help="With an app: do not back up what is there now before overwriting it",
  ),
  description="`kelso restore <app> <backup>` puts one app back as a backup "
  "holds it. `kelso restore <path>` restores kelso's state and every app from "
  "the backups at <path>, onto a kelso that holds no app yet: the second step "
  "after `kelso init --with-phrase`.",
  activity="restore",
)
def restore_(args, ctx: KelsoCtx) -> None:
  if args.backup is None:
    _restore_everything(Path(args.target).expanduser(), ctx, yes=args.yes)
    return
  # Not resolved against the catalog: an app removed since can come back.
  app, restic = AppID(args.target), backups_lib.repository(ctx)
  plan = restore_plan(app, args.backup, ctx, restic)
  backup_first = not args.no_backup
  if not args.yes and not _confirmed(plan, backup_first):
    print("Nothing restored.")
    return
  restore(plan, ctx, restic, backup_first=backup_first)
  print(f"Restored {app} from backup {plan.backup.id}")


def _confirmed(plan: RestorePlan, backup_first: bool) -> bool:
  app, backup = plan.app_id, plan.backup
  bulk = ", bulk volumes" if "bulk" in backup.snapshots else ""
  print(f"Restoring {app} from backup {backup.id} ({backup.time}) replaces:")
  print(f"  its data volumes{bulk}")
  print(f"  {plan.config_path} (config, secrets)")
  print(f"  {plan.run_path} (loaded bundle, compose)")
  print("  its route and host-port allocations")
  exists = plan.run_path.exists() or plan.config_path.exists()
  if exists and not backup_first:
    print(f"What {app} holds right now is destroyed, not backed up (--no-backup).")
  elif exists and plan.is_latest_pre_restore:
    print(f"This is the newest {PRE_RESTORE} backup, so no new one is taken first.")
  elif exists:
    print(f"What {app} holds now is backed up first.")
  return confirm(f"Restore {app} to {backup.id}?")


def _restore_everything(path: Path, ctx: KelsoCtx, *, yes: bool) -> None:
  if not path.is_dir():
    raise ValueError(
      f"{path} is not a directory. Restore one app with "
      f"`kelso restore <app> <backup>`, or all of kelso with "
      f"`kelso restore <backups directory>`."
    )
  # Before anything is restored, which is when re-linking a volume root is
  # still free. A kelso that holds apps is refused by `recover` itself.
  layout = None if held_apps(ctx) else recorded_layout(ctx, path)
  if layout is not None:
    print(f"When the backup was taken ({layout.taken}), at {layout.kelso_root}:")
    rows = [
      (
        name,
        then or "(a directory in the root)",
        "same here" if then == now else now or "(a directory here)",
      )
      for name, then, now in layout.compared(ctx)
    ]
    print(table(rows, ["PATH", "POINTED AT", "HERE"]))
    print("")
    moved = "A volume root here points somewhere else. Restore anyway?"
    if layout.differs(ctx) and not yes and not confirm(moved):
      print("Nothing restored. Re-link what should move, then restore again.")
      return
  # Restore's progress goes to stderr; the layout belongs before it.
  sys.stdout.flush()
  own = path.resolve() == ctx.config.backups_root.resolve()
  result = recover(ctx, path)
  print(f"Restored kelso {result.kelso_id}'s configuration and state")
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
    raise _failures(f"{len(result.failed)} app(s) could not be restored", result.failed)


NAME = arg("name", metavar="NAME")


@command(
  "secret",
  "Host secrets, the recovery phrase, and revealing a secret",
  formatter_class=RAW,
  description=(
    "Host secrets are values kelso keeps encrypted in its database rather\n"
    "than in config.toml, such as a route provider's password or API key.\n"
    "config.toml refers to one by name from an arg ending in _secret:\n"
    "\n"
    "  [route_provider.web.args]\n"
    '  password_secret = "route_provider.web.password"\n'
    "\n"
    "With no command, lists every secret config.toml refers to and every\n"
    "one stored, and whether each is set."
  ),
)
def secret_list(args, ctx: KelsoCtx) -> None:
  stored = set(ctx.kelso_db.list_secrets())
  refs = ctx.config.secret_references()
  names = sorted({*stored, *refs})
  if not names:
    print(
      "No host secrets yet. A route provider in config.toml names the one "
      'it needs with an arg like password_secret = "route_provider.web.password"; '
      "set it with `kelso secret set <name>`."
    )
    return
  rows = [
    [
      name,
      "set" if name in stored else "missing",
      ", ".join(refs.get(name, [])) or "(nothing in config.toml)",
    ]
    for name in names
  ]
  print(table(rows, ["NAME", "STATUS", "USED BY"]))
  if any(name not in stored for name in names):
    print("\nSet a missing one with `kelso secret set <name>`.")


@command(
  "secret set",
  "Set a host secret, asked for on a terminal, otherwise read from stdin",
  NAME,
  activity="secret",
)
def secret_set(args, ctx: KelsoCtx) -> None:
  # Asked for before the lock, which nothing else should wait on while you type.
  value = read_secret(args.name)
  if not value:
    raise ValueError(f"No value given for {args.name!r}; nothing was stored")
  with ctx.kelso_lock("secret set"):
    db = ctx.kelso_db
    verb = "Replaced" if args.name in db.list_secrets() else "Set"
    db.set_secret(args.name, value)
  print(f"{verb} host secret {args.name!r}")


@command("secret unset", "Remove a host secret", NAME, activity="secret")
def secret_unset(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("secret unset"):
    db = ctx.kelso_db
    if args.name not in db.list_secrets():
      raise ValueError(f"No host secret {args.name!r}; `kelso secret` lists them")
    db.del_secret(args.name)
  print(f"Removed host secret {args.name!r}")


@command(
  "secret reveal",
  "Print a secret in plaintext",
  arg("names", nargs="+", metavar="[APP] NAME"),
  description=(
    "With APP, prints that app's secret config value NAME; without, the host "
    "secret NAME that config.toml refers to."
  ),
)
def secret_reveal(args, ctx: KelsoCtx) -> None:
  if len(args.names) > 2:
    raise ValueError("Give NAME for a host secret, or APP NAME for an app's")
  if len(args.names) == 1:
    (name,) = args.names
    value = ctx.kelso_db.get_secret(name)
    if value is None:
      raise ValueError(f"No host secret {name!r}; `kelso secret` lists them")
    print(value)
    return
  raw, name = args.names
  app = ctx.resolve_app_id(raw)
  with ctx.locked(f"secret reveal {app}", app):
    secret, value = ctx.app_store(app).get_config(name)
  if value is None:
    raise ValueError(f"{app} has no {name} set; `kelso config {app}` lists its config")
  if not secret:
    raise ValueError(f"{name} is not a secret; `kelso config {app} {name}` prints it")
  print(value)


@command(
  "secret rekey",
  "Make a new recovery phrase and re-encrypt every secret under it",
  flag(
    "--phrase", help="Enter an existing recovery phrase instead of making a new one"
  ),
  description="Makes a new recovery phrase, re-encrypts every app secret and "
  "host secret under the key it derives, and shows the phrase. "
  "The old key is kept, to read backups taken under it. Rekeying does not "
  "undo an exposed key: whoever had it could already read every secret, so "
  "change the secrets themselves too.",
  activity="rekey",
)
def secret_rekey(args, ctx: KelsoCtx) -> None:
  if args.phrase:
    entered = input(f"Enter the {recovery.WORDS} words, separated by spaces: ")
    entropy = recovery.entropy_from_phrase(entered.split())
  else:
    entropy = recovery.new_entropy()
  result = rekey(ctx, entropy)
  print(
    f"Re-encrypted {result.values} value(s) across {result.apps} app(s) and "
    f"kelsodb under the new key.\n"
  )
  if not args.phrase:
    show_phrase(recovery.phrase(entropy))
  if result.unreadable:
    raise ValueError(
      f"{len(result.unreadable)} value(s) could not be decrypted with any key on "
      "file and were left as they were. Set them again with `kelso config`."
    )


@command("secret recovery-phrase", "Show this kelso's recovery phrase")
def secret_recovery_phrase(args, ctx: KelsoCtx) -> None:
  keyfile = recovery.read_keyfile(ctx.config.master_keyfile)
  if keyfile.seed is None:
    raise ValueError(
      f"No recovery phrase in {ctx.config.master_keyfile}. Make one with "
      "`kelso secret rekey`."
    )
  print(recovery.format_phrase(recovery.phrase(keyfile.seed)))


group("repo", "Manage the repos apps come from", required=True)


def _report_contested(ctx: KelsoCtx) -> None:
  for line in repo_lib.contested_lines(ctx):
    logger.warning(line)


@command(
  "repo add",
  "Add a repo of apps",
  arg("location", help="A github:// url, or a directory on this machine"),
  arg("--name", default="", help="Name it something other than the default"),
  description=repo_lib.USAGE,
  activity="repo-add",
)
def repo_add(args, ctx: KelsoCtx) -> None:
  result = repo_lib.add(ctx, args.location, name=args.name)
  print(f"Added repo {result.repo.name} -> {result.repo.describe()}")
  if (done := result.mirrored) is not None:
    print(
      f"Mirrored {len(done.bundles)} apps at {done.sha[:8]} "
      f"({fmt_size(done.total_bytes)})"
    )
  _report_contested(ctx)


@command(
  "repo update",
  "Bring mirrored repos up to the remote",
  arg("name", nargs="?", default="", help="One repo, or all of them"),
  activity="repo-update",
)
def repo_update(args, ctx: KelsoCtx) -> None:
  results = repo_lib.update(ctx, args.name)
  if not results:
    print("No mirrored repos to update.")
    return
  for result in results:
    if result.unchanged:
      print(f"{result.name}: already at {result.sha[:8]}")
    else:
      print(
        f"{result.name}: {result.sha[:8]} "
        f"({len(result.bundles)} apps, {fmt_size(result.total_bytes)})"
      )
  _report_contested(ctx)


@command(
  "repo remove",
  "Drop a repo and its mirrored copy",
  arg("name", help="Repo to remove"),
  activity="repo-remove",
)
def repo_remove(args, ctx: KelsoCtx) -> None:
  result = repo_lib.remove(ctx, args.name)
  if result.bound:
    logger.warning(
      f"These apps were loaded from {result.name}: {', '.join(result.bound)}.\n"
      f"They keep running -- what is loaded under var/run/ is already a copy -- but "
      f"kelso will no longer see updates for them."
    )
  print(f"Removed repo {result.name}")


@command("repo list", "Show configured repos and their apps")
def repo_list(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("repo list"):
    inventory = ctx.inventory
    # One read of the activity log for every app, rather than one per row.
    actions = read_app_actions(ctx)

    def status(entry: CatalogEntry) -> str:
      origin = inventory.origins.get(entry.app_id)
      if entry.app_id not in inventory.loaded or origin not in (None, entry.path):
        return "-"
      action = actions.get(entry.app_id)
      return action[1] if action else "loaded"

    def version(entry: CatalogEntry) -> str:
      try:
        return load_bundle(entry.path).app_spec().version
      except ValueError:
        return "invalid"

    blocks = []
    for name, repo in ctx.config.repos.items():
      entries = [e for e in inventory.catalog if e.repo == name]
      state = ctx.kelso_db.get_repo_state(name) if repo.mirrored else None
      at = f" {state['sha'][:8]}" if state else ""
      header = f"Repo: {name} {len(entries)} apps {repo.describe()}{at}"
      block = f"{header}\n{'=' * len(header)}"
      if entries:
        rows = [
          (
            e.app_id,
            status(e),
            version(e),
            str(
              e.path.relative_to(repo.path)
              if e.path.is_relative_to(repo.path)
              else e.path
            ),
          )
          for e in entries
        ]
        headers = ["APP_ID", "STATUS", "VERSION", "PATH"]
        block += "\n" + table(rows, headers, disable_numparse=True)
      blocks.append(block)
    print("\n\n".join(blocks))
