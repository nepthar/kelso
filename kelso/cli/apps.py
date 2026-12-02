"""Commands that act on apps: start, stop, load, remove, update, and the rest."""

import argparse
import logging

from kelso.cli.base import DANGER, YES, arg, command, confirm, flag, table
from kelso.lib import lifecycle
from kelso.lib.activity import BY_CLI
from kelso.lib.apps import AppID
from kelso.lib.bundle import load_bundle
from kelso.lib.describe import (
  access_card,
  format_access_card,
  location_receipt,
  published_urls,
)
from kelso.lib.docker import docker_run_command
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import PURGE, RESET, RM, UNLOAD, RemovalPlan, update_spec
from kelso.lib.lifecycle.run import ShellRecord, shell_command
from kelso.lib.run_layout import AppRunData
from kelso.lib.spec import AppSpec

logger = logging.getLogger("kelso.cli")

WAIT = lifecycle.DEFAULT_WAIT
APP_OR_PATH = "App ID (e.g. io.example.myapp or myapp) or path to an app"


def _timeout(what: str):
  return arg(
    "--timeout",
    type=float,
    default=WAIT,
    metavar="SECONDS",
    help=f"How long {what} (default: {WAIT})",
  )


def _force(verb: str):
  return flag(
    "--force", help=f"{verb} even though this id was last loaded from somewhere else"
  )


def _after_dashes(words: list[str] | None) -> list[str]:
  return list(words or [])[1 if words and words[0] == "--" else 0 :]


def review(spec: AppSpec, ctx: KelsoCtx | None, *, accept_danger: bool) -> bool:
  """Print spec's access card; ask about DANGER unless it is what is loaded."""
  items = access_card(spec, ctx)
  loaded = None
  if ctx is not None:
    try:
      loaded = ctx.loaded_spec(spec.app)
    except ValueError:
      pass  # a loaded copy that no longer parses is what loading fixes
  if loaded is not None and access_card(loaded, ctx) == items:
    print(format_access_card(items))
    return True
  heading = "Access Card" if loaded is None else "Access has changed - Access Card"
  print(format_access_card(items, heading=heading))
  if accept_danger or not any(item.level == "danger" for item in items):
    return True
  return confirm(
    f"{spec.app} has access marked DANGER (above). Load it anyway?",
    flag="--accept-danger",
  )


def start_hint(app: AppID, run_data: AppRunData) -> str:
  values = run_data.config_values
  unset = [name for name, value in values.items() if value.value is None]
  if not unset:
    return f"Start it with: kelso start {app}"
  secret = [n for n in unset if values[n].config.secret]
  plain = " ".join(f"{name}=<value>" for name in unset if name not in secret)
  commands = [f"kelso config {app} {plain}"] if plain else []
  commands += [f"kelso config {app} {name}=-" for name in secret]
  lines = [f"Set {', '.join(unset)} with:", *(f"  {c}" for c in commands)]
  return "\n".join([*lines, f"Then start it with: kelso start {app}"])


@command(
  "start",
  "Start an app, loading it first if needed (accepts app id or .klso path)",
  arg(
    "app",
    metavar="APP",
    help=f"{APP_OR_PATH[:-7]} a .klso directory or .klso.md file",
  ),
  _force("Start"),
  flag("--wait", help="Wait for the app to be healthy before exiting"),
  _timeout("--wait waits for the app to be healthy"),
  DANGER,
  activity="start",
)
def start(args, ctx: KelsoCtx) -> None:
  target = lifecycle.load_target(ctx, args.app, force=args.force)
  app = target.app_id
  if not ctx.is_loaded(app):
    spec = load_bundle(target.require_bundle()).app_spec()
    if not review(spec, ctx, accept_danger=args.accept_danger):
      print("Nothing started.")
      return
  result = lifecycle.start(app, ctx, target.bundle)
  if args.wait:
    lifecycle.ensure_ready(app, wait=args.timeout)
  print(location_receipt(result.spec, result.run_data, ctx))


@command(
  "stop", "Stop a running app", arg("app_id", help="App ID to stop"), activity="stop"
)
def stop(args, ctx: KelsoCtx) -> None:
  lifecycle.stop(ctx.resolve_app_id(args.app_id, prefer_loaded=True), ctx)


@command(
  "restart",
  "Stop an app and start it again, applying any config changes",
  arg("app_id", help="App ID to restart"),
  activity="restart",
)
def restart(args, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app_id, prefer_loaded=True)
  result = lifecycle.restart(app, ctx)
  print(f"Restarted {app}")
  for url in published_urls(result.spec, result.run_data, ctx):
    print(f"  {url}")


@command(
  "load",
  "Load or re-load an app from its bundle, restarting it if running",
  arg("app", metavar="APP", help=APP_OR_PATH),
  _force("Load"),
  DANGER,
  activity="load",
)
def load(args, ctx: KelsoCtx) -> None:
  target = lifecycle.load_target(ctx, args.app, force=args.force)
  app, bundle = target.app_id, target.require_bundle()
  spec = load_bundle(bundle).app_spec()
  if not review(spec, ctx, accept_danger=args.accept_danger):
    print("Nothing loaded.")
    return
  result = lifecycle.reload_app(app, bundle, ctx)
  loaded = result.load
  for name in loaded.dropped_volumes:
    logger.warning(
      f"volume {name} is no longer declared in the manifest; "
      f"its link is gone but its data was left in place"
    )
  print(f"Loaded {app} at {ctx.run_path(app)}")
  print(f"  from {lifecycle.load_source(target, bundle, ctx)}")
  if result.was_running:
    heading = f"Restarted {app}"
    print(location_receipt(loaded.spec, loaded.run_data, ctx, heading=heading))
  else:
    print(start_hint(app, loaded.run_data))


@command(
  "update",
  "Update an app from where it was loaded from, backing it up first",
  arg("app", metavar="APP", help="App ID to update"),
  flag(
    "--no-backup",
    help="Update without backing up first, when the backup disk is not there",
  ),
  flag("--start", help="Start the app after updating, even if it was stopped"),
  _timeout("to wait for the app to be healthy"),
  DANGER,
  activity="update",
)
def update(args, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app, prefer_loaded=True)
  if not review(update_spec(app, ctx), ctx, accept_danger=args.accept_danger):
    print("Nothing updated.")
    return
  done = lifecycle.update(
    app, ctx, backup=not args.no_backup, start_after=args.start, wait=args.timeout
  )
  print(done.summary(app))


# mode: (what it asks, what it says when done)
REMOVALS = {
  UNLOAD: ("Unload", "Unloaded {app}. Configuration and volume data were kept."),
  RM: ("Remove", "Removed {app}. Its data and configuration were kept."),
  RESET: (
    "Reset",
    "Reset {app}. Its configuration was kept; `kelso start {app}` starts it afresh.",
  ),
  PURGE: ("Purge", "Purged {app}."),
}


def _tier(name: str, mode: str, help: str):
  return arg(
    name, dest="mode", action="store_const", const=mode, help=help, exclusive=True
  )


@command(
  "unload",
  "Stop an app and remove its loaded copy, keeping its data and config",
  arg("app_id", help="App ID to unload"),
  YES,
  mode=UNLOAD,
  activity="unload",
)
@command(
  "rm",
  "Unload a stopped app and delete its temp and logs; --reset, --purge: more",
  arg("app_id", help="App ID to remove"),
  _tier(
    "--reset",
    RESET,
    "Delete every volume too, keeping its config, so it next starts as when "
    "first loaded; host volumes are never touched",
  ),
  _tier("--purge", PURGE, "Delete everything: volumes, config, secrets, and routes"),
  YES,
  mode=RM,
  activity="rm",
)
def remove(args, ctx: KelsoCtx) -> None:
  plan = lifecycle.removal_plan(ctx.resolve_app_id(args.app_id), ctx, mode=args.mode)
  app, (ask, done) = plan.app_id, REMOVALS[plan.mode]
  if not args.yes:
    if plan.mode == UNLOAD:
      print(
        f"Configuration and volume data will be kept. Use `kelso rm {app}` "
        f"to delete its temp and logs too."
      )
    else:
      _describe_removal(plan)
    if not confirm(f"{ask} {app}?"):
      print("Nothing removed.")
      return
  lifecycle.rm(plan, ctx)
  print(done.format(app=app))
  if plan.mode != UNLOAD:
    return
  try:
    has_source = ctx.inventory.bundle(app) is not None
  except ValueError:
    has_source = True  # several repos carry it; `kelso load` says how to pick one
  if has_source:
    print(f"Load it again with `kelso load {app}`.")
  else:
    print(
      f"No repo has {app} any more. To load it again, put its bundle "
      f"in a repo (`kelso repo list`) or pass its path to `kelso load`."
    )


def _describe_removal(plan: RemovalPlan) -> None:
  app, lines = plan.app_id, []
  for path in plan.volume_paths:
    volumes = sorted(p for p in path.iterdir() if p.is_dir()) if path.is_dir() else []
    lines += [str(volume) for volume in volumes] or [str(path)]
  print(f"This {'empties' if plan.empties else 'deletes'} {app}'s volumes:")
  for line in lines or ["nothing -- this app has no such volumes on disk"]:
    print(f"  {line}")
  if plan.purges:
    print("along with its configuration, secrets, and route allocations.")
  else:
    print("Its configuration and address are kept.")
  for path in plan.host_paths:
    print(f"The host volume at {path} is left alone.")
  print(f"If you want this data back, back it up first: kelso backup run {app}")


def _start_group(default: int):
  return arg(
    "group",
    type=int,
    choices=range(10),
    nargs="?",
    default=default,
    metavar="N",
    help=f"start_group, 0 to 9 (default: {default})",
  )


@command(
  "up",
  "Start apps by start_group, 1 to N (default 9); stops nothing",
  _start_group(9),
  _timeout("to wait for a group to be ready"),
  activity="up",
)
def up(args, ctx: KelsoCtx) -> None:
  if lifecycle.up(ctx, args.group, wait=args.timeout):
    raise SystemExit(1)


@command(
  "down",
  "Stop apps by start_group, 9 down to N+1 (default 0); starts nothing",
  _start_group(0),
  activity="down",
)
def down(args, ctx: KelsoCtx) -> None:
  if lifecycle.down(ctx, args.group):
    raise SystemExit(1)


@command(
  "cmd",
  "List or run commands defined in an app's manifest",
  arg("app_id", help="App ID"),
  arg("cmd_name", nargs="?", help="Command name from [commands]; omit to list"),
  arg("args", nargs=argparse.REMAINDER, help="Arguments forwarded to the command"),
  activity=lambda a: "cmd" if a.cmd_name else None,
)
def cmd(args, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app_id)
  if args.cmd_name is not None:
    extra = _after_dashes(args.args)
    raise SystemExit(lifecycle.run_command(app, args.cmd_name, extra, ctx))
  if not ctx.loaded_paths(app).compose_path.is_file():
    raise ValueError(f"App {app} is not loaded; run `kelso load {app}` first")
  commands = ctx.require_loaded_spec(app).commands
  if not commands:
    print(f"No commands defined for {app}")
    return
  rows = [(name, c.desc or "-", c.run_unit) for name, c in sorted(commands.items())]
  print(table(rows, ["COMMAND", "DESCRIPTION", "RUN_UNIT"]))


# No lock for shell or logs: either can last hours and must not shut out stop
# or reload.
@command(
  "shell",
  "Open a shell in one of an app's running containers",
  arg("app_id", help="App ID"),
  arg("unit", nargs="?", default="main", help="Run unit to open it in (default: main)"),
)
def shell(args, ctx: KelsoCtx) -> None:
  found = shell_command(args.app_id, args.unit, ctx)
  if found.commands:
    print(f"Commands in {found.unit}:")
    for c in found.commands:
      print(f"  {c.cmd}  # {c.name}")
  record = ShellRecord(ctx, found.app_id, {"unit": found.unit}, started_by=BY_CLI)
  code = None
  try:
    code = docker_run_command(
      found.docker_args, cwd=found.cwd, json_output=False, check=False, env=found.env
    ).returncode
  finally:
    record.close("disconnected" if code is None else f"exited {code}", ok=code == 0)
  if code:
    raise SystemExit(code)


@command(
  "logs",
  "Show logs for a loaded app",
  flag("-f", "--follow", help="Follow log output"),
  arg("--tail", metavar="N", help="Number of lines to show from the end of the logs"),
  arg("app_id", help="App ID"),
  arg(
    "passthrough",
    nargs=argparse.REMAINDER,
    help="Extra args after -- passed to docker compose logs",
  ),
)
def logs(args, ctx: KelsoCtx) -> None:
  extra = ["--follow"] if args.follow else []
  if args.tail is not None:
    extra += ["--tail", str(args.tail)]
  app = ctx.resolve_app_id(args.app_id, prefer_loaded=True)
  lifecycle.logs(app, extra + _after_dashes(args.passthrough), ctx)
