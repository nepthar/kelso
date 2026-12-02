"""Commands that only look: status, ps, net, doctor, activity."""

import json
import logging
import os
import socket
import time
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import psutil

from kelso import VERSION
from kelso.cli.base import arg, command, flag, table
from kelso.lib import activity as activity_lib
from kelso.lib import views
from kelso.lib.apps import AppID, read_last_app_action
from kelso.lib.bundle import CatalogEntry, is_pathlike, load_bundle
from kelso.lib.describe import access_card, access_view, published_urls, status_receipt
from kelso.lib.doctor import diagnose
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import PROXIED_MODES
from kelso.lib.metric import KELSO_DIRS, cpu_used_ratio
from kelso.lib.net import (
  decide,
  domain_rows,
  is_proxied_and_running,
  kproxy_admin,
  last_run,
  listed_as,
  waiting_note,
)
from kelso.lib.observations import (
  FINISHED,
  OK,
  STOPPED,
  UNLOADED,
  AppObservation,
  RunState,
  observe,
)
from kelso.lib.run_layout import load_run_data, moved_route_binds
from kelso.lib.spec import AppSpec
from kelso.lib.util import fmt_size

logger = logging.getLogger("kelso.cli")

EMPTY = "-"


@command(
  "status",
  "Show the host, apps, routes, and storage; or one app",
  arg(
    "app",
    nargs="?",
    metavar="APP",
    help="App ID, its last part, <app>@<repo>, or a path to a bundle",
  ),
  flag("--all", help="With APP, also show its access card, volumes and config"),
  flag(
    "--json", help="With APP, print what it resolves to and its access card, as JSON"
  ),
  description=(
    "With APP, shows what APP resolves to -- a loaded app, or the bundle "
    "`kelso start` would load it from -- then its state, version, containers "
    "and routes. --all adds its access card, volumes and config. A name "
    "that matches several apps is an error that lists them."
  ),
)
def status(args, ctx: KelsoCtx) -> None:
  if args.app:
    _one_app(args.app, ctx, as_json=args.json, full=args.all)
    return
  if args.json or args.all:
    raise ValueError(f"{'--json' if args.json else '--all'} needs an APP")
  with ctx.kelso_lock("status"):
    sections = [_host(), _apps(ctx), _routes(ctx), _locations(ctx), _volumes(ctx)]
    sections += [_backups(ctx), _doctor(ctx)]
  print("\n\n".join(sections))


def _host() -> str:
  uptime = timedelta(seconds=int(time.time() - psutil.boot_time()))
  mem, swap = psutil.virtual_memory(), psutil.swap_memory()
  load = " ".join(f"{n:.2f}" for n in os.getloadavg())
  return (
    f"{socket.gethostname()} · kelso {VERSION} · up {uptime}\n"
    f"CPU     {cpu_used_ratio():.0%} of {psutil.cpu_count()} cores, load {load}\n"
    f"Memory  {mem.percent:.0f}% of {fmt_size(mem.total)}\n"
    f"Swap    {swap.percent:.0f}% of {fmt_size(swap.total)}"
  )


def _apps(ctx: KelsoCtx) -> str:
  rows = []
  for app in views.apps_view(ctx):
    running, total = app["containers"]["running"], app["containers"]["total"]
    config = app["configured"] or "-"
    if app["changes_pending"] and running:
      config += ", restart to apply"
    spec = ctx.loaded_spec(app["app_id"])
    if note := waiting_note(spec, ctx) if spec is not None else "":
      config += f", {note}"
    state = f"{app['status']} {running}/{total}" if total else "-"
    rows.append((app["app_id"], state, config, app["last_action"] or "-"))
  if not rows:
    return "Apps\nNone loaded."
  return f"Apps\n{table(rows, ['APP', 'STATUS', 'CONFIG', 'LAST ACTION'])}"


def _routes(ctx: KelsoCtx) -> str:
  lines = []
  for observation in ctx.observations():
    try:
      spec = ctx.loaded_spec(observation.app_id) if observation.loaded else None
    except ValueError:
      continue
    if spec is not None:
      urls = published_urls(spec, load_run_data(spec, ctx), ctx)
      lines += [f"{observation.app_id}: {url}" for url in urls]
  return "Routes\n" + ("\n".join(lines) or "None published.")


def _locations(ctx: KelsoCtx) -> str:
  root = ctx.config.kelso_root

  def short(path: Path) -> str:
    if path.is_relative_to(root):
      return str(Path("$kelso") / path.relative_to(root))
    return str(path)

  def where(path: Path) -> str:
    if path.is_symlink():
      shown = f"→ {short(path.parent / path.readlink())}"
      return shown if path.exists() else f"{shown} (missing)"
    return short(path) if path.exists() else f"{short(path)} (not created yet)"

  kinds = sorted(ctx.config.volume_roots.items())
  places = [(f"volumes/{kind}", path) for kind, path in kinds]
  places += [(entry.name, entry.root(ctx)) for entry in KELSO_DIRS]
  rows = [("$kelso", str(root)), *((name, where(path)) for name, path in places)]
  for tag, volume in sorted(ctx.config.host_volumes.items()):
    missing = "" if volume.path.is_dir() else " (missing)"
    rows.append((f"{tag} (host)", f"{short(volume.path)}{missing}"))
  return f"Locations\n{table(rows, ['FOLDER', 'PATH'])}"


def _volumes(ctx: KelsoCtx) -> str:
  rows = []
  roots = views.volume_roots_view(ctx)
  for root in roots:
    if root["used"] is None:
      rows.append((root["kind"], "-", "-", "path is missing"))
      continue
    free, total = root["available"], root["used"] + root["available"]
    size = "-" if root["bytes"] is None else fmt_size(root["bytes"])
    rows.append(
      (root["kind"], root["device"], size, f"{fmt_size(free)} ({free / total:.0%})")
    )
  shown = f"Volumes\n{table(rows, ['KIND', 'DEVICE', 'SIZE', 'FREE'])}"
  if any(root["used"] is not None and root["bytes"] is None for root in roots):
    shown += "\nNo sizes: kelsod is not recording them; see `kelso doctor`."
  return shown


def _backups(ctx: KelsoCtx) -> str:
  last = ctx.kelso_db.last_backup_run()
  if last is None:
    return "Backups    none yet; `kelso backup run` takes one"
  outcome = f"{len(last['failed'])} failed" if last["failed"] else "ok"
  return f"Backups    last {last['time']} ({last['reason']}), {outcome}"


def _doctor(ctx: KelsoCtx) -> str:
  prognosis = diagnose(ctx)
  found = f"{len(prognosis.problems)} problems, {len(prognosis.warnings)} warnings"
  if prognosis.problems or prognosis.warnings:
    found += "; see `kelso doctor`"
  return f"Doctor     {found}"


def _one_app(raw: str, ctx: KelsoCtx, *, as_json: bool, full: bool) -> None:
  if is_pathlike(raw):
    source = Path(raw).expanduser().resolve()
    with ctx.kelso_lock(f"status {source}"):
      spec = load_bundle(source).app_spec()
      if as_json:
        entry = CatalogEntry(spec.app, source, None)
        print(json.dumps(_resolution(spec.app, entry, spec, ctx)))
      else:
        print(status_receipt(spec, None, ctx, full=full, bundle_line=str(source)))
    return

  name, _, repo = raw.partition("@")
  app = ctx.inventory.app_id(name, repo=repo)
  entry = ctx.inventory.bundle(app, repo)
  if as_json:
    print(json.dumps(_resolution(app, entry, _json_spec(app, entry, ctx), ctx)))
    return
  with ctx.locked(f"status {app}", app):
    loaded = ctx.loaded_spec(app)
    spec = loaded or ctx.bundle_spec(app)
    notes: list[str] = []
    if loaded is not None:
      if ctx.manifest_stale(app):
        notes.append(
          f"manifest has changed, `kelso load {app}` may be required to reflect changes"
        )
      observation = observe(app, ctx)
      if observation.changes_pending and observation.running_count:
        notes.append(
          f"config has changed since {app} started; restart to apply: "
          f"`kelso restart {app}`"
        )
      if moved := moved_route_binds(loaded, ctx):
        notes.append(moved)

    where = "-" if entry is None else str(entry.path)
    if entry is not None and entry.repo:
      where += f" (repo {entry.repo})"
    state = ctx.run_state(app)
    print(
      status_receipt(
        spec,
        load_run_data(spec, ctx) if loaded is not None else None,
        ctx,
        full=full,
        containers={c.run_unit: c.status or c.state for c in state.containers},
        notes=tuple(notes),
        bundle_line=(
          f"loaded from {where}"
          if loaded is not None
          else f"not loaded; `kelso start` loads it from {where}"
        ),
        state_line=_state_line(state),
        last_action=read_last_app_action(app, ctx) or "-",
      )
    )


def _resolution(
  app: AppID, entry: CatalogEntry | None, spec: AppSpec | None, ctx: KelsoCtx
) -> dict:
  return {
    "app": str(app),
    "loaded": app in ctx.inventory.loaded,
    "bundle": str(entry.path) if entry else None,
    "repo": entry.repo if entry else None,
    "access": access_view(spec, ctx) if spec else [],
  }


def _json_spec(app: AppID, entry: CatalogEntry | None, ctx: KelsoCtx) -> AppSpec | None:
  """The spec status shows, or None; deploy resolves apps whose manifest is broken."""
  try:
    if spec := ctx.loaded_spec(app):
      return spec
    return load_bundle(entry.path).app_spec() if entry else None
  except (ValueError, RuntimeError):
    return None


def _state_line(state: RunState) -> str:
  total = len(state.containers)
  if state.running_count:
    return f"running, {state.running_count}/{total or state.running_count} containers"
  if total and all(c.finished for c in state.containers):
    return f"finished, 0/{total} containers"
  return f"exited, 0/{total} containers" if total else "not running"


@command(
  "ps",
  "List loaded Kelso apps and their state",
  flag(
    "-a",
    "--all",
    help="Also list apps that are not loaded but whose config or data kelso kept",
  ),
)
def ps(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("ps"):
    rows = []
    for seen in ctx.observations():
      if not (seen.loaded or (args.all and seen.known)):
        continue
      unloaded = seen.state == UNLOADED
      try:
        spec = (
          _bundle_spec(seen.app_id, ctx) if unloaded else ctx.loaded_spec(seen.app_id)
        )
        config = _ps_config(seen, spec, ctx)
      except ValueError as e:
        logger.warning("%s", e)
        spec, config = None, "broken manifest"
      state = _ps_status(seen, spec)
      if spec is not None and seen.loaded:
        state = ", ".join(filter(None, (state, waiting_note(spec, ctx))))
      volumes, version = EMPTY, EMPTY
      if spec is not None:
        version = spec.version
        volumes = str(len(spec.volumes))
        if unloaded:
          volumes = f"{volumes} kept" if seen.volumes_exist else EMPTY
      if seen.update_version:
        version += f" ({seen.update_version} available)"
      elif seen.newer_images:
        version += " (newer image)"
      rows.append(
        (seen.app_id, state, config, volumes, seen.last_action or EMPTY, version)
      )
    headers = ["APP_ID", "STATUS", "CONFIG", "VOLUMES", "LAST_ACTION", "VERSION"]
    print(table(rows, headers, disable_numparse=True))


def _bundle_spec(app: AppID, ctx: KelsoCtx) -> AppSpec | None:
  try:
    return ctx.bundle_spec(app)
  except ValueError:
    return None


def _ps_status(seen: AppObservation, spec: AppSpec | None) -> str:
  if not seen.loaded:
    return seen.state
  state = seen.status(*((spec.run_units, spec.one_shots) if spec else ()))
  if state in (STOPPED, FINISHED):
    return state
  return "running" if state == OK else f"running ({state})"


def _ps_config(seen: AppObservation, spec: AppSpec | None, ctx: KelsoCtx) -> str:
  if not seen.config_exists:
    return EMPTY
  if seen.state == UNLOADED:
    if spec is None:
      return "kept"
    return views.config_status(spec, ctx.app_store(seen.app_id))
  if spec is None:
    return EMPTY
  if load_run_data(spec, ctx).start_blockers:
    return "missing"
  # Complete; a start applies it, so only what is running can be behind.
  return "restart" if seen.changes_pending and seen.running_count else "ready"


VERDICTS = {"allow": "allow", "deny": "deny", "forget": None}
PAST = {"allow": "allowed", "deny": "denied", "forget": "forgot"}


@command(
  "net",
  "Show what an app behind kproxy reaches, and allow or deny domains",
  arg("app", metavar="APP", help="App ID of a loaded app"),
  arg("action", nargs="?", choices=sorted(VERDICTS)),
  arg("domain", nargs="?", metavar="DOMAIN"),
  description=(
    "With no action, shows the app's network mode, the domains it is waiting "
    "on, and its traffic by domain. A decision covers the domain and its "
    "subdomains, is kept across loads, and applies to a running app at once."
  ),
  activity=lambda a: "net" if a.action else None,
)
def net(args, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app)
  if (args.action is None) != (args.domain is None):
    raise ValueError(
      f"Give both an action and a domain: kelso net {app} allow tmdb.org"
    )
  with ctx.locked(f"net {app}", app):
    spec = ctx.require_loaded_spec(app)
    if args.action:
      name = decide(spec, args.domain, VERDICTS[args.action], ctx)
      print(f"{PAST[args.action]} {name} and its subdomains")
    else:
      _show_net(spec, ctx)


def _show_net(spec: AppSpec, ctx: KelsoCtx) -> None:
  data = load_run_data(spec, ctx)
  for item in access_card(spec, ctx):
    if item.category == "Outbound":
      print(item.summary if item.level != "danger" else f"[DANGER] {item.summary}")
      for detail in item.details:
        print(f"  {detail}")
  decided = ctx.app_store(spec.app).list_hosts()
  if data.network_mode not in PROXIED_MODES:
    print(
      f"\nNot behind kproxy, so nothing is counted. To see what it reaches: "
      f"kelso config {spec.app} network.mode=watch"
    )
    if decided:
      print("\nYour decisions apply once it is:")
      print(_net_table(spec, {}, decided))
    return
  if not is_proxied_and_running(spec, ctx):
    print(f"\nNot running: kelso start {spec.app}")
    last = last_run(spec.app, ctx)
    if last is not None:
      print("\n" + net_summary(spec, last, decided, data.network_mode))
    elif decided:
      print("\n" + _net_table(spec, {}, decided))
    return
  pending = kproxy_admin(spec.app, ctx, "GET", "/pending") or []
  if pending:
    print("\nWaiting for you (each connection is held up to 60s):")
    rows = [(p["domain"], ", ".join(sorted(p["hosts"]))) for p in pending]
    print(table(rows, ["DOMAIN", "HOSTS"]))
    print(f"Decide with: kelso net {spec.app} allow|deny {pending[0]['domain']}")
  stats = kproxy_admin(spec.app, ctx, "GET", "/stats") or {}
  print("\nTraffic since kproxy started:")
  print(_net_table(spec, stats, decided))


def net_summary(
  spec: AppSpec,
  last: Mapping[str, Any],
  decided: Mapping[str, str],
  mode: str,
  *,
  config_cmd: str = "kelso config",
) -> str:
  stats = last.get("stats") or {}
  lines = ["Traffic in its last run:", _net_table(spec, stats, decided)]
  pending = [p["domain"] for p in last.get("pending") or []]
  if pending:
    lines.append(f"Still waiting when it stopped: {', '.join(pending)}")
  unlisted = sorted(
    domain
    for domain, listeners in stats.items()
    if any(
      lst in ("http", "https") and c.get("allowed") for lst, c in listeners.items()
    )
    and listed_as(spec, domain) is None
  )
  if unlisted:
    lines.append("Reached but not in the manifest; to list them, add to [connections]:")
    lines += [
      f'  {d.split(".")[0].replace("-", "_")} = {{ kind = "web", hosts = ["{d}"] }}'
      for d in unlisted
    ]
  if mode == "restrict":
    lines.append(
      "In restrict, a name not listed fails at its DNS lookup and isn't counted. "
      f"To see those: {config_cmd} {spec.app} network.mode=watch"
    )
  return "\n".join(lines)


def _net_table(
  spec: AppSpec, stats: Mapping[str, Any], decided: Mapping[str, str]
) -> str:
  def rule(row) -> str:
    if row["verdict"]:
      return f"{PAST[row['verdict']]} by you"
    return f"listed ({row['listed']})" if row["listed"] else "-"

  rows = [
    (
      row["domain"],
      rule(row),
      row["conns"],
      row["refused"],
      fmt_size(row["bytes_in"]),
      fmt_size(row["bytes_out"]),
      row["last_seen"][:19].replace("T", " ") or "-",
    )
    for row in domain_rows(spec, stats, (), decided)
  ]
  headers = ["DOMAIN", "RULE", "CONNS", "REFUSED", "IN", "OUT", "LAST SEEN (UTC)"]
  return table(rows, headers, disable_numparse=True) if rows else "(nothing yet)"


@command("doctor", "Report orphaned or inconsistent Kelso state")
def doctor(args, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("doctor"):
    prognosis = diagnose(ctx)
  if not prognosis.problems and not prognosis.warnings:
    print("No problems found")
    return
  for title, findings in (
    ("Problems", prognosis.problems),
    ("Warnings", prognosis.warnings),
  ):
    if findings:
      print(f"{title}:")
    for found in findings:
      subject = f"{found.subject}: " if found.subject else ""
      print(f"  {subject}{found.message}")
  if not prognosis.healthy:
    raise SystemExit(1)


@command(
  "activity",
  "What kelso ran unattended, and what each run printed",
  arg(
    "app_id",
    nargs="?",
    help='Narrow to one app (or "kelso" for runs that name no app)',
  ),
  arg(
    "-n",
    "--last",
    type=int,
    default=20,
    metavar="N",
    help="How many runs to list (default: 20)",
  ),
  arg(
    "--show",
    nargs="?",
    const=1,
    type=int,
    metavar="N",
    help="Print the output of the Nth listed run (default: 1, the newest)",
  ),
)
def activity(args, ctx: KelsoCtx) -> None:
  app = args.app_id
  if app and app != activity_lib.KELSO_DIR:
    try:
      app = str(ctx.resolve_app_id(app))
    except (ValueError, RuntimeError):
      pass
  runs = activity_lib.list_runs(ctx, app=app, limit=max(args.last, args.show or 0))
  if not runs:
    where = f" for {app}" if app else ""
    print(
      f"No recorded activity{where}. Anything that changes an app or kelso lands here."
    )
    return
  if args.show is not None:
    if not 1 <= args.show <= len(runs):
      raise ValueError(f"--show {args.show}: only {len(runs)} run(s) on record")
    entry = runs[args.show - 1]
    if not entry["available"]:
      raise ValueError(
        f"The output of that run ({entry['log']}) has been pruned; "
        f"its index record above is all that remains"
      )
    print(activity_lib.read_run_log(ctx, entry["log"]).rstrip("\n"))
    return
  for index, entry in enumerate(runs, start=1):
    what = f"{entry['verb']} {entry['app_id'] or ''}".strip()
    log = entry["log"] if entry["available"] else f"{entry['log']} (pruned)"
    ms = entry["duration_ms"]
    took = "-" if ms is None else f"{ms / 1000:.1f}s"
    print(
      f"{index:>3}  {entry['ts']}  {entry['status']:<8}  {took:>7}  "
      f"{entry['started_by'] or '-':<8}  {what:<24}  var/logs/{log}"
    )
