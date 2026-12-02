"""Commands about the host itself: cleanup, cron, routes, system, agent-help."""

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from kelso.cli.base import Refused, arg, command, flag, group, parse_kv, table
from kelso.cli.config import collect
from kelso.jobs import BUILTINS, JOBS, builtin_schedules, set_builtin_enabled
from kelso.lib import service
from kelso.lib.activity import BY_CLI
from kelso.lib.apps import AppID
from kelso.lib.config import (
  NONE_ROUTE_PROVIDER_TAG,
  add_host_volume,
  remove_host_volume,
  set_host_volume,
)
from kelso.lib.cronexpr import describe
from kelso.lib.kelso import KelsoCtx, lock_holder_hint
from kelso.lib.lifecycle import TEMP_AND_LOGS, UNUSED, cleanup, cleanup_plan
from kelso.lib.lifecycle.loading import volumes_on_disk
from kelso.lib.lifecycle.remove import held_apps, purge
from kelso.lib.lifecycle.run import cron_lock_path, cron_runs, set_cron_enabled, tick
from kelso.lib.routes import (
  NoopRouteProvider,
  apply_route_provider_config,
  get_route_provider,
  resolve_route_provider,
  route_provider_config_request,
)
from kelso.lib.util import fmt_size, path_size

logger = logging.getLogger("kelso.cli")

NO_SYSTEMD = (
  "This machine does not run systemd, so kelsod was not installed as a service. "
  "Run `kelsod` in a terminal if you need the admin socket and daemon."
)
TOPICS = Path(__file__).parent.parent / "agent_help"
# pyproject.toml copies these in from docs/ when kelso is built.
TOPICS_FROM_DOCS = ("install", "manifest", "volumes")
INDEX = "index"


@command("root", "Print the kelso root path")
def root(args, ctx: KelsoCtx) -> None:
  print(ctx.config.kelso_root)


@command(
  "agent-help",
  "Instructions for an agent driving kelso, by topic",
  arg("topic", nargs="?", default=INDEX),
)
def agent_help(args, ctx: KelsoCtx | None) -> None:
  found = {path.stem: path for path in TOPICS.glob("*.md")}
  for name in TOPICS_FROM_DOCS:
    found.setdefault(name, TOPICS.parent.parent / "docs" / f"{name}.md")
  topics = {name: path for name, path in sorted(found.items()) if path.is_file()}
  if args.topic not in topics:
    raise ValueError(
      f"No agent-help topic {args.topic!r}; `kelso agent-help` lists them"
    )
  print(topics[args.topic].read_text().rstrip())
  if args.topic == INDEX:
    print("\n## Topics\n")
    for name, path in topics.items():
      if name != INDEX:
        title = path.read_text().partition("\n")[0].lstrip("# ")
        print(f"  kelso agent-help {name:<13} {title}")


@command(
  "cleanup",
  "Show what kelso no longer needs; --apply deletes it",
  arg(
    "app",
    nargs="?",
    metavar="APP",
    help="Only what this app left: its orphaned routes, or with --temp its temp",
  ),
  flag(
    "--temp",
    help="Empty the temp and logs volumes of stopped apps instead; they stay loaded",
  ),
  flag("--apply", help="Delete what is shown"),
  activity=lambda a: "cleanup" if a.apply else None,
)
def cleanup_(args, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app, prefer_loaded=True) if args.app else None
  with ctx.kelso_lock("cleanup"):
    plan = cleanup_plan(ctx, TEMP_AND_LOGS if args.temp else UNUSED, app=app)
  for item in plan.skipped:
    logger.info("Leaving the temp and logs of %s: it is running", item.app)
  if not plan.items:
    print("Nothing to clean up.")
    return
  rows = [
    [i.kind, i.app or "", i.detail, "?" if i.size is None else fmt_size(i.size)]
    for i in plan.items
  ]
  print(table(rows, ["WHAT", "APP", "DETAIL", "SIZE"]))
  if args.apply:
    cleanup(plan, ctx)
    print(f"\nFreed up to {fmt_size(plan.size)}.")
    return
  print(f"\nUp to {fmt_size(plan.size)} can be freed.")
  words = ["kelso cleanup", *([str(app)] if app else [])]
  words += [*(["--temp"] if args.temp else []), "--apply"]
  logger.info("Nothing was deleted. Run `%s` to delete these.", " ".join(words))


# Each unit takes over once a time is more than two of it.
UNITS = (
  ("second", 1),
  ("minute", 60),
  ("hour", 60 * 60),
  ("day", 24 * 60 * 60),
  ("month", 30 * 24 * 60 * 60),
  ("year", 365 * 24 * 60 * 60),
)


def in_words(seconds: float) -> str:
  if seconds <= 0:
    return "due"
  name, size = UNITS[0]
  for unit, length in UNITS[1:]:
    if seconds > 2 * length:
      name, size = unit, length
  count = round(seconds / size)
  return f"in {count} {name}{'' if count == 1 else 's'}"


@command("cron", "List upcoming cron jobs; tick runs due ones")
def cron_list(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("cron"):
    runs = cron_runs(ctx)
  now = datetime.now(UTC)
  rows = []
  for run in runs:
    when = in_words((run.next_at - now).total_seconds())
    if not run.enabled:
      when = "disabled"
    elif not run.runnable:
      when = f"{when} (app stopped)"
    rows.append((run.app_id, run.name, when))
  print(table(rows, tablefmt="plain") if rows else "No cron jobs.")
  disabled = ctx.kelso_db.disabled_builtins()
  builtins = [
    (
      verb,
      "disabled"
      if verb in disabled
      else describe(schedule)
      if schedule
      else "not scheduled",
    )
    for verb, schedule in builtin_schedules(ctx).items()
  ]
  print("\nKelso's own, run by kelsod:")
  print(table(builtins, tablefmt="plain"))


@command("cron tick", "Run every cron job that is due now")
def cron_tick(args, ctx: KelsoCtx) -> None:
  ran = tick(ctx, by="cron tick", started_by=BY_CLI, echo=sys.stderr)
  if ran is None:
    raise ValueError(
      "A cron tick is already running; nothing was started.\n"
      + lock_holder_hint(cron_lock_path(ctx)).rstrip()
    )
  for run in ran:
    print(f"Ran {run.app_id} {run.name}")
  if not ran:
    print("No cron jobs ran.")


def _cron_switch(name: str, help: str, enabled: bool):
  return command(
    f"cron {name}",
    help,
    arg("name", metavar="APP|NAME"),
    arg("job", nargs="?", metavar="JOB"),
    description=f"{help}. APP JOB names an app's cron job; one NAME "
    f"alone names one of kelso's own: {', '.join(BUILTINS)}.",
    enabled=enabled,
  )


@_cron_switch("enable", "Put a disabled job back on its schedule", True)
@_cron_switch("disable", "Stop a job running on its schedule until enabled", False)
def cron_enable(args, ctx: KelsoCtx) -> None:
  if args.job is not None:
    app = ctx.resolve_app_id(args.name, prefer_loaded=True)
    with ctx.app_lock(app, f"cron {app} {args.job}"):
      set_cron_enabled(ctx, app, args.job, args.enabled)
    return
  if args.name not in BUILTINS:
    raise ValueError(
      f"{args.name!r} is not one of kelso's own jobs ({', '.join(BUILTINS)}); "
      f"for an app's cron job give the app and the job: `kelso cron disable APP JOB`"
    )
  with ctx.kelso_lock(f"cron {args.name}"):
    set_builtin_enabled(ctx, args.name, args.enabled)


group("route", "Manage routes and route providers")

PROVIDER_HELP = "Provider tag (default: default_route_provider)"
PROVIDER = arg("provider", nargs="?", help=PROVIDER_HELP)
PROVIDER_FLAG = arg("--provider", "-p", dest="provider", help=PROVIDER_HELP)
SUBDOMAIN = arg("subdomain", help="Subdomain under the provider domain")


def _provider(ctx: KelsoCtx, tag: str | None):
  """The (tag, provider, domain) a route command acts on."""
  tag = tag or ctx.config.default_route_provider
  if tag == NONE_ROUTE_PROVIDER_TAG:
    raise ValueError(
      f"No route provider selected (default is {NONE_ROUTE_PROVIDER_TAG!r}); "
      f"pass a provider tag or set default_route_provider in config.toml"
    )
  if tag not in ctx.config.route_providers:
    known = ", ".join(sorted(ctx.config.route_providers))
    raise ValueError(f"No route provider tagged {tag!r}; known tags: {known}")
  provider = get_route_provider(ctx, tag)
  if isinstance(provider, NoopRouteProvider):
    raise ValueError(f"Route provider {tag!r} is a noop provider")
  return tag, provider, ctx.config.provider_domain(tag)


@command("route check", "Validate a configured route provider", PROVIDER)
def route_check(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("routes check"):
    tag, provider, _ = _provider(ctx, args.provider)
    if errors := provider.validate():
      lines = "".join(f"\n  - {err}" for err in errors)
      raise ValueError(f"Route provider {tag!r} is not usable:{lines}")
    print(f"Route provider {tag!r} OK")


@command(
  "route add",
  "Register a manual route",
  SUBDOMAIN,
  arg("port", type=int, help="Host port to forward to"),
  PROVIDER_FLAG,
  activity="route-add",
)
def route_add(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("routes add"):
    tag, provider, domain = _provider(ctx, args.provider)
    provider.register_route(AppID("manual"), args.port, args.subdomain, domain)
    print(f"Added {args.subdomain}.{domain} -> :{args.port} via {tag}")


@command(
  "route remove",
  "Unregister a manual route",
  SUBDOMAIN,
  PROVIDER_FLAG,
  activity="route-remove",
)
def route_remove(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("routes remove"):
    tag, provider, domain = _provider(ctx, args.provider)
    provider.unregister_route(args.subdomain, domain)
    print(f"Removed {args.subdomain}.{domain} via {tag}")


@command("route list", "List registered routes", PROVIDER)
def route_list(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("routes list"):
    _, provider, domain = _provider(ctx, args.provider)
    routes = provider.list_routes()
    if not routes:
      print("No routes")
      return
    rows = [(f"https://{sub}.{domain}", dest) for sub, dest in routes]
    print(table(rows, ["URL", "DESTINATION"]))


@command(
  "route add-provider",
  "Configure a route provider interactively",
  arg("tag", help="Tag to file it under in config.toml"),
  arg("--kind", default="", help="Provider implementation, e.g. cloudflare_tunnel"),
  activity="route-provider-add",
)
def route_add_provider(args, ctx: KelsoCtx) -> None:
  tag = args.tag
  with ctx.kelso_lock("routes add-provider"):
    provider = resolve_route_provider(tag, ctx, args.kind)
    response = collect(
      route_provider_config_request(tag, provider, ctx),
      f"have a person run `kelso route add-provider {tag}` in a terminal",
    )
    if not response:
      print("No changes")
      return
    apply_route_provider_config(tag, provider, response, ctx)
    print(f"Configured route provider {tag!r}; check it with `kelso route check {tag}`")


group(
  "system",
  "Set up and tear down this host: service, host volumes, purge, cmd",
  required=True,
)


def install_service(root: Path) -> None:
  if not service.has_systemd():
    raise RuntimeError(NO_SYSTEMD)
  print(f"Wrote {service.write_unit(root)}")
  service.activate()
  if not service.stays_up():
    raise RuntimeError(
      f"kelsod started but did not stay running. See why with "
      f"`journalctl --user-unit {service.UNIT_NAME}`, fix it, then run "
      f"`kelso system service` again."
    )
  print(f"kelsod is running as {service.UNIT_NAME}, and will start at boot.")
  print(f"  Logs: journalctl --user-unit {service.UNIT_NAME}")


@command(
  "system service",
  "Write kelsod's systemd user unit, then start it now and at boot",
  activity="service",
)
def system_service(args, ctx: KelsoCtx) -> None:
  install_service(ctx.config.kelso_root)


@command("system volumes", "List all volumes with their sizes")
def system_volumes(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("volumes"):
    rows = sorted(
      (v.app_id, v.name, v.kind, v.use, fmt_size(path_size(v.path)))
      for v in volumes_on_disk(ctx)
    )
    print(table(rows, ["app_id", "volume", "type", "use", "size"]))


@command(
  "system cmd",
  "Run one of kelso's own scheduled jobs now",
  arg("command", choices=BUILTINS, metavar="COMMAND"),
  description="Runs one of the jobs kelsod schedules for itself, now, whether "
  "or not it is enabled. `kelso cron` lists them.",
)
def system_cmd(args, ctx: KelsoCtx) -> None:
  # The CLI's own handler already shows kelso's log lines.
  JOBS[args.command].call({}, ctx, started_by=BY_CLI, echo=sys.stderr, echo_logs=False)


@command(
  "system host-volume",
  "List, add, change or remove [host_volume] entries in config.toml",
  arg("--add", metavar="TAG=PATH", help="Declare a new host volume"),
  arg("--set", dest="set_", metavar="TAG=PATH", help="Replace an existing one"),
  arg("--rm", metavar="TAG", help="Remove one"),
  flag("--readonly", help="With --add/--set: apps may only mount it read-only"),
  flag(
    "--require-mount",
    help="With --add/--set: refuse to start unless the path is a mount point",
  ),
  activity=lambda a: "host-volume" if a.add or a.set_ or a.rm else None,
)
def system_host_volume(args, ctx: KelsoCtx) -> None:
  if sum(map(bool, (args.add, args.set_, args.rm))) > 1:
    raise ValueError("Use one of --add, --set or --rm at a time")
  options = {"readonly": args.readonly, "require_mount": args.require_mount}
  with ctx.kelso_lock("host-volume"):
    if args.add:
      tag, path = parse_kv(args.add, "--add")
      add_host_volume(ctx, tag, path, **options)
      print(f"Added host volume {tag} -> {path}")
    elif args.set_:
      tag, path = parse_kv(args.set_, "--set")
      set_host_volume(ctx, tag, path, **options)
      print(f"Set host volume {tag} -> {path}")
    elif args.rm:
      remove_host_volume(ctx, args.rm)
      print(f"Removed host volume {args.rm}")
    elif volumes := sorted(ctx.config.host_volumes.items()):
      rows = [
        (
          tag,
          str(v.path),
          "yes" if v.readonly else "",
          "yes" if v.require_mount else "",
        )
        for tag, v in volumes
      ]
      print(table(rows, ["tag", "path", "readonly", "require_mount"]))
    else:
      print("No host volumes declared.")


@command(
  "system purge",
  "Delete every app, its data and config, so kelso can be restored",
  flag("-y", "--yes", help="Do not ask first"),
  description="Stops and purges every app: its loaded copy, config, secrets, "
  "volumes and routes, as `kelso rm --purge` does for one. Leaves config.toml, "
  "the recovery phrase, repos, backups/ and the volume roots -- links "
  "included -- as they are, so `kelso restore <backups directory>` can follow.",
  activity="purge",
)
def system_purge(args, ctx: KelsoCtx) -> None:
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
    last = ctx.kelso_db.last_backup_run()
    print(f"This permanently deletes {len(apps)} app(s), with their data and config:")
    for app in apps:
      print(f"  {app}")
    print(
      f"The last backup ran {last['time']}." if last else "Kelso has never backed up."
    )
    try:
      answer = input("Type purge to delete them: ")
    except EOFError:
      answer = ""
    if answer.strip() != "purge":
      print("Nothing purged.")
      return
  for app in purge(ctx):
    print(f"Purged {app}")
  print("Kelso holds no apps now; `kelso restore <backups directory>` can follow.")
