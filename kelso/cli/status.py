import argparse
import json
import os
import socket
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import psutil
from tabulate import tabulate

from kelso import VERSION
from kelso.cli.backup import outcome
from kelso.cli.ps import status_word
from kelso.lib import views
from kelso.lib.access import access_view
from kelso.lib.app_inventory import CatalogEntry
from kelso.lib.apps import AppID, read_app_status
from kelso.lib.backup import BackupHealth, backup_health
from kelso.lib.bundle import is_pathlike, load_bundle
from kelso.lib.doctor import InspectedApp, diagnose_host, inspect_apps, run_problem
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lists import AppFacts, app_facts, lists_of
from kelso.lib.metric import KELSO_DIRS, cpu_used_ratio
from kelso.lib.net import waiting_note
from kelso.lib.observations import finished_one_shots, observe
from kelso.lib.receipt import published_urls, status_receipt
from kelso.lib.run_layout import load_run_data, moved_route_binds
from kelso.lib.spec import AppSpec
from kelso.lib.util import fmt_size


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "status",
    help="Show the host, apps, routes, and storage; or one app",
    description=(
      "With APP, shows what APP resolves to -- a loaded app, or the bundle "
      "`kelso start` would load it from -- then its state, version, containers "
      "and routes. --all adds its access card, volumes and config. A name "
      "that matches several apps is an error that lists them."
    ),
  )
  parser.add_argument(
    "apps",
    nargs="*",
    metavar="APP",
    help="App IDs, their last parts, <app>@<repo>, or paths to bundles",
  )
  parser.add_argument(
    "--all",
    action="store_true",
    help="With APP, also show its access card, volumes and config",
  )
  parser.add_argument(
    "--json",
    action="store_true",
    help=(
      "With APP, print what it resolves to and its access card, as JSON; one "
      "line for each APP"
    ),
  )
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  # Every name before anything is printed.
  targets = [_target(raw, ctx) for raw in args.apps]
  for index, target in enumerate(targets):
    if index and not args.json:
      print()
    _one_app(target, ctx, as_json=args.json, full=args.all)
  if targets:
    return
  if args.json or args.all:
    raise ValueError(f"{'--json' if args.json else '--all'} needs an APP")
  with ctx.kelso_lock("status"):
    apps = inspect_apps(ctx)
    health = backup_health(ctx)
    sections = [
      _host(),
      *_apps_and_routes(apps, ctx),
      _locations(ctx),
      _volumes(ctx),
      _backups(health),
      _doctor(ctx, apps, health),
    ]
  print("\n\n".join(sections))


def _host() -> str:
  uptime = timedelta(seconds=int(time.time() - psutil.boot_time()))
  mem = psutil.virtual_memory()
  swap = psutil.swap_memory()
  load = " ".join(f"{n:.2f}" for n in os.getloadavg())
  return "\n".join(
    [
      f"{socket.gethostname()} · kelso {VERSION} · up {uptime}",
      f"CPU     {cpu_used_ratio():.0%} of {psutil.cpu_count()} cores, load {load}",
      f"Memory  {mem.percent:.0f}% of {fmt_size(mem.total)}",
      f"Swap    {swap.percent:.0f}% of {fmt_size(swap.total)}",
    ]
  )


def _apps_and_routes(apps: list[InspectedApp], ctx: KelsoCtx) -> tuple[str, str]:
  rows = []
  lines = []
  for inspected in apps:
    observation, spec = inspected.observation, inspected.spec
    if not observation.loaded:
      continue
    facts = app_facts(observation, ctx, spec)
    app = views.app_summary(facts, spec, broken=inspected.manifest_error is not None)
    running, total = app["containers"]["running"], app["containers"]["total"]
    config = app["configured"] or "-"
    if facts.needs_restart:
      config += ", restart to apply"
    if spec and facts.run_data:
      if note := waiting_note(facts, ctx):
        config += f", {note}"
      for url in published_urls(spec, facts.run_data, ctx):
        lines.append(f"{spec.app}: {url}")
    rows.append(
      (
        observation.app_id,
        f"{facts.status} {running}/{total}" if total else facts.status,
        config,
        observation.last_action or "-",
      )
    )
  table = (
    tabulate(rows, headers=["APP", "STATUS", "CONFIG", "LAST ACTION"])
    if rows
    else "None loaded."
  )
  return f"Apps\n{table}", "Routes\n" + ("\n".join(lines) or "None published.")


def _locations(ctx: KelsoCtx) -> str:
  root = ctx.config.kelso_root
  places = [
    *(
      (f"volumes/{kind}", path)
      for kind, path in sorted(ctx.config.volume_roots.items())
    ),
    *((entry.name, entry.root(ctx)) for entry in KELSO_DIRS),
  ]
  rows = [("$kelso", str(root))]
  rows += [(name, _where(path, root)) for name, path in places]
  # Host volumes are the operator's own folders: kelso never creates them.
  for tag, volume in sorted(ctx.config.host_volumes.items()):
    missing = "" if volume.path.is_dir() else " (missing)"
    rows.append((f"{tag} (host)", f"{_short(volume.path, root)}{missing}"))
  return f"Locations\n{tabulate(rows, headers=['FOLDER', 'PATH'])}"


def _where(path: Path, root: Path) -> str:
  if path.is_symlink():
    target = path.readlink()
    if not target.is_absolute():
      target = path.parent / target
    shown = f"→ {_short(target, root)}"
    return shown if path.exists() else f"{shown} (missing)"
  if not path.exists():
    return f"{_short(path, root)} (not created yet)"
  return _short(path, root)


def _short(path: Path, root: Path) -> str:
  if path.is_relative_to(root):
    return str(Path("$kelso") / path.relative_to(root))
  return str(path)


def _volumes(ctx: KelsoCtx) -> str:
  rows = []
  roots = views.volume_roots_view(ctx)
  for root in roots:
    if root["used"] is None:
      rows.append((root["kind"], "-", "-", "path is missing"))
      continue
    total = root["used"] + root["available"]
    free = root["available"]
    rows.append(
      (
        root["kind"],
        root["device"],
        "-" if root["bytes"] is None else fmt_size(root["bytes"]),
        f"{fmt_size(free)} ({free / total:.0%})",
      )
    )
  headers = ["KIND", "DEVICE", "SIZE", "FREE"]
  table = f"Volumes\n{tabulate(rows, headers=headers)}"
  if any(root["used"] is not None and root["bytes"] is None for root in roots):
    table += "\nNo sizes: kelsod is not recording them; see `kelso doctor`."
  return table


def _backups(health: BackupHealth) -> str:
  if health.paused:
    return "Backups    schedule paused by dev_mode; `kelso backup run` skips dev apps"
  last = health.last_run
  if last is None:
    return "Backups    none yet; `kelso backup run` takes one"
  line = f"Backups    last {last['time']} ({last['reason']}), {outcome(last)}"
  failed = health.last_scheduled
  if failed is not None and failed != last and health.scheduled_failures:
    line += f"; scheduled {failed['time']}, {outcome(failed)}"
  return line


def _doctor(ctx: KelsoCtx, apps: list[InspectedApp], health: BackupHealth) -> str:
  prognosis = diagnose_host(ctx, apps, health)
  found = f"{len(prognosis.problems)} problems, {len(prognosis.warnings)} warnings"
  if prognosis.problems or prognosis.warnings:
    found += "; see `kelso doctor`"
  return f"Doctor     {found}"


@dataclass(frozen=True)
class _Target:
  app: AppID
  entry: CatalogEntry | None
  # The bundle's own spec, for one named by path.
  spec: AppSpec | None = None


def _target(raw: str, ctx: KelsoCtx) -> _Target:
  if is_pathlike(raw):
    source = Path(raw).expanduser().resolve()
    spec = load_bundle(source).app_spec()
    return _Target(spec.app, CatalogEntry(spec.app, source), spec)
  name, _, repo = raw.partition("@")
  app = ctx.inventory.app_id(name, repo=repo)
  return _Target(app, ctx.inventory.bundle(app, repo))


def _one_app(target: _Target, ctx: KelsoCtx, *, as_json: bool, full: bool) -> None:
  app, entry = target.app, target.entry
  if target.spec is not None:
    assert entry is not None
    with ctx.kelso_lock(f"status {entry.path}"):
      if as_json:
        print(json.dumps(_resolution(app, entry, target.spec, ctx)))
        return
      print(
        status_receipt(target.spec, None, ctx, full=full, bundle_line=str(entry.path))
      )
    return

  if as_json:
    print(json.dumps(_resolution(app, entry, _json_spec(app, entry, ctx), ctx)))
    return
  with ctx.locked(f"status {app}", app):
    loaded = ctx.loaded_spec(app)
    spec = loaded or ctx.bundle_spec(app)
    dev = None

    notes: tuple[str, ...] = ()
    if loaded is not None:
      facts = app_facts(observe(app, ctx), ctx, loaded)
      dev = facts.run_data.dev_source if facts.run_data else None
      if problem := run_problem(facts.observation, facts.status):
        notes += (problem,)
      if facts.needs_reload:
        again = f"--dev {dev}" if dev else str(app)
        notes += (
          f"manifest has changed, `kelso load {again}` may be required to "
          f"reflect changes. Review them with `kelso diff {app}`.",
        )
      if facts.needs_restart:
        notes += (
          f"config has changed since {app} started; restart to apply: "
          f"`kelso restart {app}`",
        )
      if moved := moved_route_binds(loaded, ctx):
        notes += (moved,)

      state = facts.observation
      last_action = state.last_action
    else:
      facts = None
      state = ctx.run_state(app)
      last_action = read_app_status(app, ctx)
    containers = state.containers
    print(
      status_receipt(
        spec,
        (facts.run_data or load_run_data(spec, ctx)) if facts else None,
        ctx,
        full=full,
        containers={c.run_unit: c.status or c.state for c in containers},
        notes=notes,
        bundle_line=_bundle_line(entry, loaded is not None, dev),
        state_line=_state_line(
          len(containers) - len(finished_one_shots(containers, spec.one_shots)),
          state.running_count,
          facts,
        ),
        last_action=last_action or "-",
      )
    )


def _resolution(
  app: AppID, entry: CatalogEntry | None, spec: AppSpec | None, ctx: KelsoCtx
) -> dict:
  return {
    "app": str(app),
    "loaded": app in ctx.inventory.loaded,
    "bundle": str(entry.path) if entry else None,
    "repo": entry.repo or None if entry else None,
    "dev": str(dev) if (dev := ctx.dev_source(app)) else None,
    **_json_state(app, ctx),
    "access": access_view(spec, ctx) if spec else [],
  }


def _json_state(app: AppID, ctx: KelsoCtx) -> dict:
  if app not in ctx.inventory.loaded:
    return {"status": None, "lists": []}
  facts = app_facts(observe(app, ctx), ctx, ctx.readable_spec(app))
  return {"status": facts.status, "lists": lists_of(facts)}


def _json_spec(app: AppID, entry: CatalogEntry | None, ctx: KelsoCtx) -> AppSpec | None:
  try:
    if spec := ctx.loaded_spec(app):
      return spec
    return load_bundle(entry.path).app_spec() if entry else None
  except (ValueError, RuntimeError):
    return None


def _bundle_line(entry: CatalogEntry | None, loaded: bool, dev: Path | None) -> str:
  if dev is not None:
    return f"dev app; its app folders are linked to {dev}, not copied"
  where = "-" if entry is None else str(entry.path)
  if entry is not None and entry.repo:
    where += f" (repo {entry.repo})"
  if loaded:
    return f"loaded from {where}"
  return f"not loaded; `kelso start` loads it from {where}"


def _state_line(total: int, running: int, facts: AppFacts | None) -> str:
  shown = status_word(facts) if facts else "not running"
  return f"{shown}, {running}/{total} containers" if total else shown
