import os
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psutil

from kelso.lib import activity, rollup
from kelso.lib import backup as backup_lib
from kelso.lib.access import access_view
from kelso.lib.app_config import resolve_config
from kelso.lib.app_inventory import CatalogEntry
from kelso.lib.apps import AppID
from kelso.lib.bundle import KLSO_MD_SUFFIX, bundle_text, load_bundle, manifest_text
from kelso.lib.cleanup import TEMP_AND_LOGS, UNUSED, cleanup_plans
from kelso.lib.compose import logs_text
from kelso.lib.config import NONE_GATEWAY_PROVIDER_TAG
from kelso.lib.configflow import ConfigRequest
from kelso.lib.cron import cron_runs
from kelso.lib.cronexpr import describe as describe_schedule
from kelso.lib.describe import AppDescription, describe
from kelso.lib.docker import KelsoRunUnitStatus
from kelso.lib.gateways import get_gateway_provider
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lists import AppFacts, app_facts, lists_of
from kelso.lib.manifest import SignInSpec
from kelso.lib.manifest_diff import compare_manifests
from kelso.lib.metric import KELSO_DIRS, filesystem_of, kelso_disks
from kelso.lib.observations import AppObservation, finished_one_shots, observe
from kelso.lib.repo import LOCAL_REPO, bound_apps
from kelso.lib.run_layout import (
  AppRunData,
  load_run_data,
  shown_environment,
)
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStateReader
from kelso.lib.volumes import volumes_on_disk


def apps_view(ctx: KelsoCtx) -> list[dict[str, Any]]:
  return [
    _listed(observation, ctx)
    for observation in ctx.observations()
    if observation.loaded
  ]


def _listed(observation: AppObservation, ctx: KelsoCtx) -> dict[str, Any]:
  facts = app_facts(observation, ctx)
  spec = facts.spec
  view = _summary(facts)
  if spec is None:
    return view
  run_data = facts.run_data or load_run_data(spec, ctx)
  containers = {c.run_unit: c for c in observation.containers}
  done = finished_one_shots(observation.containers, spec.one_shots)
  view.update(
    {
      "description": spec.description,
      "run_units": {
        "running": sum(
          _unit_state(containers.get(name)) == "running" for name in spec.run_units
        ),
        "total": len(spec.run_units) - len(done),
      },
      **_route_view(describe(spec, run_data, ctx)),
      "issues": [
        {"problem": issue.problem, "fix": issue.fix}
        for issue in run_data.start_blockers
      ],
    }
  )
  return view


def metrics_view(ctx: KelsoCtx, prefix: str, hours: int) -> dict[str, Any]:
  until = int(datetime.now(UTC).timestamp())
  since = until - hours * 60 * 60
  tier = rollup.tier_for(until - since)
  rollups = rollup.read_rollups(ctx, tier, prefix, since, until)
  return {
    "since": since,
    "until": until,
    "step": tier.bucket_s,
    "metrics": {
      key.removeprefix("gauge/"): [
        {"t": r.t, "v": r.mean, "min": r.low, "max": r.high} for r in buckets
      ]
      for key, buckets in rollups.items()
    },
    "latest": {
      key.removeprefix("gauge/"): {"t": e.unix_seconds, "v": float(e.value)}
      for key, e in ctx.read_gauges(prefix).items()
    },
  }


def catalog_view(ctx: KelsoCtx) -> list[dict[str, Any]]:
  catalog = ctx.inventory.catalog
  return [
    {"name": name, "apps": [_catalog_app(e, ctx) for e in catalog if e.repo == name]}
    for name in ctx.config.repos
  ]


def _catalog_app(entry: CatalogEntry, ctx: KelsoCtx) -> dict[str, Any]:
  spec, error = _catalog_spec(entry)
  store = ctx.existing_app_store(entry.app_id) if spec is not None else None
  loaded = ctx.readable_spec(entry.app_id) if spec else None
  return {
    "app_id": entry.app_id,
    "display_name": spec.display_name if spec else "",
    "version": spec.version if spec else None,
    "error": error,
    "description": spec.description if spec else "",
    "author": spec.author if spec else "",
    "url": spec.url if spec else "",
    "repo": entry.repo,
    "state": ctx.app_state(entry.app_id),
    "configured": config_status(spec, store) if spec else None,
    "manifest": manifest_text(entry.path),
    "text": bundle_text(entry.path),
    "markdown": entry.path.name.endswith(KLSO_MD_SUFFIX),
    "manifest_stale": bool(
      loaded and spec and compare_manifests(loaded.manifest, spec.manifest)
    ),
    "access": access_view(spec, ctx) if spec else [],
  }


def config_status(spec: AppSpec, store: AppStateReader | None) -> str:
  missing = any(
    resolved.problem or (resolved.value is None and not resolved.config.generator)
    for resolved in resolve_config(spec, store).values()
  )
  return "missing" if missing else "ready"


def repos_view(ctx: KelsoCtx) -> list[dict[str, Any]]:
  catalog = ctx.inventory.catalog
  out = []
  for name, repo in ctx.config.repos.items():
    state = ctx.kelso_db.get_repo_state(name) if repo.mirrored else None
    out.append(
      {
        "name": name,
        "kind": repo.kind,
        "location": repo.describe(),
        "url": repo.remote.url if repo.remote else None,
        "path": str(repo.path),
        "exists": repo.path.is_dir(),
        "removable": name != LOCAL_REPO,
        "apps": sum(e.repo == name for e in catalog),
        "bound_apps": list(bound_apps(ctx, name)),
        "sha": state["sha"] if state else None,
        "updated_at": state["at"] if state else None,
      }
    )
  return out


def contested_view(ctx: KelsoCtx) -> dict[str, list[str]]:
  return {app_id: sorted(repos) for app_id, repos in ctx.inventory.contested().items()}


def _catalog_spec(entry: CatalogEntry) -> tuple[AppSpec | None, str | None]:
  try:
    return load_bundle(entry.path).app_spec(), None
  except (ValueError, RuntimeError) as e:
    return None, str(e)


def _gauge_bytes(gauges: dict[str, Any], name: str) -> int | None:
  entry = gauges.get("gauge/" + name)
  if entry is None:
    return None
  try:
    return int(float(entry.value))
  except ValueError:
    return None


def volumes_view(ctx: KelsoCtx) -> list[dict[str, Any]]:
  gauges = ctx.read_gauges("volume_size_bytes/")
  volumes = volumes_on_disk(ctx)
  apps = {v.app_id for v in volumes}
  dev = {app for app in apps if ctx.dev_source(app)}
  bulk = {
    app: store.backed_up_bulk()
    for app in apps
    if (store := ctx.existing_app_store(app))
  }
  return [
    {
      "app_id": str(v.app_id),
      "name": v.name,
      "kind": v.kind,
      "path": str(v.path),
      "use": v.use,
      "backup": backup_lib.volume_backup(
        v.kind, v.name, bulk.get(v.app_id, frozenset()), dev=v.app_id in dev
      ).included,
      "bytes": _gauge_bytes(gauges, f"volume_size_bytes/{v.app_id}/{v.kind}/{v.name}"),
    }
    for v in volumes
  ]


def host_volumes_view(ctx: KelsoCtx) -> list[dict[str, Any]]:
  gauges = ctx.read_gauges("volume_size_bytes//host/")
  return [
    {
      "tag": tag,
      "path": str(volume.path),
      "readonly": volume.readonly,
      "require_mount": volume.require_mount,
      "exists": volume.path.is_dir(),
      "bytes": _gauge_bytes(gauges, f"volume_size_bytes//host/{tag}"),
    }
    for tag, volume in sorted(ctx.config.host_volumes.items())
  ]


def config_request_view(request: ConfigRequest) -> dict[str, Any]:
  return {**asdict(request), "missing": request.missing()}


def gateway_providers_view(ctx: KelsoCtx) -> list[dict[str, Any]]:
  return [
    {"tag": tag, "kind": entry.kind, "domain": entry.domain}
    for tag, entry in sorted(ctx.config.gateway_providers.items())
    if tag != NONE_GATEWAY_PROVIDER_TAG
  ]


def published_routes_view(ctx: KelsoCtx, tag: str) -> list[dict[str, Any]]:
  provider = get_gateway_provider(ctx, tag)
  domain = ctx.config.provider_domain(tag)
  return [
    {
      "subdomain": route.subdomain,
      "url": f"https://{route.subdomain}.{domain}",
      "destination": route.destination,
      "app": route.app,
    }
    for route in provider.published_routes()
  ]


def kelso_dirs_view(ctx: KelsoCtx) -> list[dict[str, Any]]:
  return [
    {
      "name": entry.name,
      "description": entry.description,
      "bytes": _gauge_bytes(ctx.read_gauges(entry.gauge), entry.gauge),
    }
    for entry in KELSO_DIRS
  ]


def host_view(ctx: KelsoCtx) -> dict[str, Any]:
  memory = psutil.virtual_memory()
  disks = []
  for disk in kelso_disks(ctx):
    usage = psutil.disk_usage(str(disk.mountpoint))
    disks.append(
      {
        "device": disk.device,
        "mountpoint": str(disk.mountpoint),
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "holds": list(disk.holds),
        "gauge": disk.gauge,
      }
    )
  return {
    "cpus": psutil.cpu_count(),
    "memory_bytes": memory.total,
    "memory_used_bytes": memory.total - memory.available,
    "uptime_seconds": int(time.time() - psutil.boot_time()),
    "processes": len(psutil.pids()),
    "load": list(os.getloadavg()),
    "disks": disks,
  }


def volume_roots_view(ctx: KelsoCtx) -> list[dict[str, Any]]:
  totals: dict[str, int] = {}
  for key, entry in ctx.read_gauges("volume_size_bytes/").items():
    _, _, app_id, kind, name = key.split("/", 4)
    root = ctx.config.volume_roots.get(kind)
    # Only volumes still on disk: a removed one keeps its last reading for hours.
    if root is not None and (root / app_id / name).is_dir():
      totals[kind] = totals.get(kind, 0) + int(float(entry.value))
  roots = []
  for kind, root in sorted(ctx.config.volume_roots.items()):
    row: dict[str, Any] = {
      "kind": kind,
      "path": str(root),
      "bytes": totals.get(kind, None if _holds_volumes(root) else 0),
      "device": None,
      "mountpoint": None,
      "used": None,
      "available": None,
    }
    filesystem = filesystem_of(root)
    if filesystem is not None:
      usage = psutil.disk_usage(str(root))
      row |= {
        "device": filesystem[0],
        "mountpoint": str(filesystem[1]),
        "used": usage.used,
        "available": usage.free,
      }
    roots.append(row)
  return roots


def _holds_volumes(root: Path) -> bool:
  return root.is_dir() and any(
    volume.is_dir()
    for app_dir in root.iterdir()
    if app_dir.is_dir()
    for volume in app_dir.iterdir()
  )


def backups_view(ctx: KelsoCtx) -> dict[str, Any]:
  health = backup_lib.backup_health(ctx)
  view: dict[str, Any] = {
    "kelso_id": ctx.kelso_id(),
    "schedule": health.schedule,
    "dev_mode": health.paused,
    "next_at": health.next_at and backup_lib.stamp(health.next_at),
    "overdue": health.overdue,
    "keep": ctx.config.backup.keep.model_dump(),
    "last_run": health.last_run,
    "last_scheduled": health.last_scheduled,
    "last_scheduled_ok": health.last_scheduled_ok,
    "scheduled_failures": health.scheduled_failures,
    "destination": health.destination and str(health.destination),
    "problem": health.problem,
    "backups": [],
  }
  if health.problem:
    return view
  try:
    restic = backup_lib.repository(ctx)
  except ValueError as e:
    view["problem"] = str(e)
    return view
  if restic.exists():
    found = backup_lib.backups(restic)
    latest_pre = backup_lib.latest_pre_restores(found)
    view["backups"] = [
      {
        "id": b.id,
        "app_id": str(b.app),
        "app_version": b.version,
        "reason": b.reason,
        "taken_at": b.time,
        "size": b.size,
        "includes": b.includes(),
        "is_latest_pre_restore": latest_pre.get(b.app) == b.id,
      }
      for b in reversed(found)
    ]
  return view


def cron_view(ctx: KelsoCtx) -> list[dict[str, Any]]:
  return [
    {
      "app_id": str(run.app_id),
      "job": run.name,
      "command": run.command,
      "schedule": run.schedule,
      "next_at": run.next_at.astimezone(UTC).isoformat(timespec="seconds"),
      "status": run.status,
      "enabled": run.enabled,
    }
    for run in cron_runs(ctx)
  ]


def cleanup_view(ctx: KelsoCtx) -> dict[str, Any]:
  plans = cleanup_plans(ctx)
  unused, temp = plans[UNUSED], plans[TEMP_AND_LOGS]
  apps = [(item, False) for item in temp.items] + [(i, True) for i in temp.skipped]
  return {
    "unused": {
      "items": [
        {
          "kind": item.kind,
          "app": str(item.app) if item.app else None,
          "detail": item.detail,
          "size": item.size,
        }
        for item in unused.items
      ],
      "size": unused.size,
    },
    "temp": {
      "apps": [
        {"app": str(item.app), "size": item.size, "running": running}
        for item, running in sorted(apps, key=lambda pair: str(pair[0].app))
      ],
      "size": temp.size,
    },
  }


def activity_view(
  ctx: KelsoCtx,
  *,
  app: str | None = None,
  verb: str | None = None,
  limit: int = 20,
) -> list[dict[str, Any]]:
  return activity.list_runs(ctx, app=app, verb=verb, limit=limit)


def activity_log_view(ctx: KelsoCtx, filename: str) -> dict[str, Any]:
  text = activity.read_run_log(ctx, filename)
  middle = filename.removesuffix(".log").split(".")[1:-1]
  return {
    "app_id": ".".join(middle) or None,
    "file": filename,
    "state": activity.run_state(text),
    "text": text,
  }


def app_logs_view(app_id: AppID, ctx: KelsoCtx, *, tail: int) -> dict[str, Any]:
  return {
    "app_id": str(app_id),
    "tail": tail,
    "text": logs_text(app_id, ctx, tail=tail),
  }


def app_view(app_id: AppID, ctx: KelsoCtx) -> dict[str, Any]:
  observation = observe(app_id, ctx)
  facts = app_facts(observation, ctx)
  spec = facts.spec
  view = _summary(facts)
  if facts.manifest_error:
    view["issues"] = [{"problem": facts.manifest_error}]
  if spec is None:
    return view

  run_data = facts.run_data or load_run_data(spec, ctx)
  description = describe(spec, run_data, ctx)
  volumes = _volumes(spec, description, ctx)
  disabled_cron = ctx.app_store(app_id).disabled_cron()
  view.update(
    {
      "description": spec.description,
      "author": spec.author,
      "url": spec.url,
      "access": access_view(spec, ctx),
      "subdomain": run_data.config_values["subdomain"].value,
      "network_mode": run_data.network_mode,
      "run_path": str(ctx.loaded_paths(app_id).run_path),
      "manifest_text": ctx.loaded_paths(app_id).manifest_path.read_text(),
      "units": _units(spec, observation, run_data),
      **_route_view(description),
      "ports": _ports(description),
      "volumes": volumes,
      "backup_note": description.backup_note,
      "volume_bytes": sum(v["bytes"] for v in volumes if v["bytes"] is not None),
      "commands": [
        {
          "name": name,
          "desc": command.desc,
          "unit": command.run_unit,
          "cmd": command.cmd,
          "cron": [
            {
              "job": job,
              "schedule": entry.schedule,
              "every": describe_schedule(entry.schedule),
              "enabled": job not in disabled_cron,
            }
            for job, entry in spec.manifest.cron.items()
            if entry.command == name
          ],
        }
        for name, command in spec.commands.items()
      ],
      "issues": [
        {"problem": issue.problem, "fix": issue.fix}
        for issue in run_data.start_blockers
      ],
    }
  )
  return view


def _summary(facts: AppFacts) -> dict[str, Any]:
  observation, spec = facts.observation, facts.spec
  return {
    "app_id": str(observation.app_id),
    "display_name": spec.display_name if spec else "",
    "version": spec.version if spec else None,
    "update_version": observation.update_version,
    "newer_images": list(observation.newer_images),
    "status": facts.status,
    "state": observation.state,
    "containers": {
      "running": observation.running_count,
      "total": facts.container_total,
    },
    "configured": facts.configured,
    "volume_count": len(spec.volumes) if spec else 0,
    "last_action": observation.last_action,
    "lists": lists_of(facts),
  }


def _units(
  spec: AppSpec, observation: AppObservation, run_data: AppRunData
) -> list[dict[str, Any]]:
  containers = {c.run_unit: c for c in observation.containers}
  units = []
  for name, unit in spec.run_units.items():
    container = containers.get(name)
    units.append(
      {
        "name": name,
        "image": unit.image,
        "restart": unit.restart,
        "state": _unit_state(container),
        "container_name": container.name if container else None,
        "container_id": container.container_id if container else None,
        # As the manifest wrote it, and as the container gets it. Never
        # `AppRunData.config_env`, which carries secret values.
        "environment": dict(unit.environment),
        "resolved_environment": shown_environment(spec, unit, run_data),
        "command": list(unit.command) if unit.command else None,
        "volumes": [
          {
            "name": vol_name,
            "path": bound.guest_path,
            "kind": bound.volume.kind,
            "readonly": bound.readonly,
            "desc": bound.volume.desc,
          }
          for vol_name, bound in unit.volumes.items()
        ],
      }
    )
  return units


def _unit_state(container: KelsoRunUnitStatus | None) -> str | None:
  if container is None:
    return None
  return "finished" if container.finished else container.state


def _sign_in_parts(sign_in: SignInSpec | None) -> list[str]:
  client = sign_in.client if sign_in else None
  declared = {
    "web": bool(sign_in and sign_in.browser),
    "client": bool(client and client.check),
    "login_paths": bool(client and client.login_paths),
    "open_paths": bool(client and client.open_paths),
  }
  return [part for part, there in declared.items() if there]


def _route_view(description: AppDescription) -> dict[str, Any]:
  routes = [
    {
      "name": fact.route.route_name,
      "sign_in": _sign_in_parts(fact.route.sign_in),
      "unit": fact.route.run_unit_name,
      "desc": fact.route.desc,
      "admin": fact.route.admin,
      "scheme": fact.route.scheme,
      "container_port": fact.route.container_port,
      "host_port": fact.host_port,
      "url": fact.url,
      "published_url": next(iter(description.provider_urls(fact)), None),
      "host_url": fact.host_url,
      "providers": [{"tag": tag, "url": url} for tag, url in fact.providers.items()],
    }
    for fact in description.routes
  ]
  return {"routes": routes, "publication_error": description.publication_error}


def _ports(description: AppDescription) -> list[dict[str, Any]]:
  return [
    {
      "name": fact.port.name,
      "unit": fact.port.run_unit_name,
      "desc": fact.port.desc,
      "proto": fact.port.proto,
      "container_port": fact.port.container_port,
      "host_port": fact.host_port,
    }
    for fact in description.ports
  ]


def _volumes(
  spec: AppSpec, description: AppDescription, ctx: KelsoCtx
) -> list[dict[str, Any]]:
  # Never walk the tree here: a `bulk` volume or a bound media library is
  # unbounded, and this runs on every page load.
  gauges = ctx.read_gauges("volume_size_bytes/")
  volumes = []
  for volume in description.volumes:
    # Host volumes are gauged under the tag they are bound to, since two apps
    # binding one host volume are looking at the same directory.
    if volume.kind == "host":
      key = f"volume_size_bytes//host/{volume.bind}" if volume.bind else None
    else:
      key = f"volume_size_bytes/{spec.app}/{volume.kind}/{volume.name}"
    assert volume.backup is not None
    volumes.append(
      {
        "name": volume.name,
        "backup": volume.backup.included,
        "backup_reason": volume.backup.reason,
        "kind": volume.kind,
        "readonly": volume.readonly,
        "path": volume.path,
        "bytes": _gauge_bytes(gauges, key) if key else None,
        "bind": volume.bind,
      }
    )
  return volumes
