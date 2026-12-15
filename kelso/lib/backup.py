import shutil
from collections.abc import Iterable, Set
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from logging import getLogger
from pathlib import Path
from typing import Any

from kelso.lib.apps import AppID
from kelso.lib.config import BackupKeep
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.kelso import KelsoCtx
from kelso.lib.recovery import backup_password_from, read_keyfile
from kelso.lib.repo import LOCAL_REPO
from kelso.lib.restic import Restic, Snapshot
from kelso.lib.util import fmt_size, path_size

logger = getLogger("kelso.backup")

# Retention: scheduled ones thin out by age, the rest are kept by count, and
# those kelso takes before an update or a restore never push yours out.
SCHEDULED = "scheduled"
MANUAL = "manual"
UPDATE = "update"
PRE_RESTORE = "pre-restore"
REASONS = (SCHEDULED, MANUAL, UPDATE, PRE_RESTORE)

DATA = "data"
BULK = "bulk"

DEV_BACKUP_NOTE = "Development apps aren't backed up."
STATE = "state"

APP_ROOT = "/kelso/app"
STATE_ROOT = "/kelso/state"


@dataclass(frozen=True)
class VolumeBackup:
  included: bool
  reason: str


def volume_backup(
  kind: str, name: str, bulk: Set[str] = frozenset(), *, dev: bool = False
) -> VolumeBackup:
  if dev:
    return VolumeBackup(False, "Development app")
  if kind == DATA:
    return VolumeBackup(True, "Persistent data")
  if kind == BULK:
    selected = name in bulk
    return VolumeBackup(selected, f"backup.{name}={'on' if selected else 'off'}")
  if kind == "app":
    return VolumeBackup(True, "Loaded bundle")
  if kind == "host":
    return VolumeBackup(False, "Back up the host folder separately")
  if kind == "temp":
    return VolumeBackup(False, "Temporary files")
  if kind == "logs":
    return VolumeBackup(False, "Logs")
  raise ValueError(f"Unknown volume kind {kind!r}")


@dataclass(frozen=True)
class Backup:
  # None for kelso's own state.
  app: AppID | None
  run: str
  time: str
  reason: str
  version: str
  kelso_id: str
  snapshots: dict[str, str]
  size: int = 0

  @property
  def id(self) -> str:
    return self.run


@dataclass
class RunResult:
  run: str
  created: bool = False
  backed_up: list[str] = field(default_factory=list)
  failed: list[str] = field(default_factory=list)


def destination_problem(ctx: KelsoCtx) -> str | None:
  root = ctx.config.backups_root
  if root.is_symlink() and not root.exists():
    return (
      f"{root} links to {root.readlink()}, which is not there. Mount the disk it "
      f"points into, or fix the link, before backing up."
    )
  if ctx.config.backup.require_mount and shares_kelso_disk(ctx):
    return (
      f"{root} resolves to {root.resolve()}, on the same filesystem as the "
      f"kelso root, and [backup] require_mount is set: the disk it should be on "
      f"is not mounted."
    )
  return None


def shares_kelso_disk(ctx: KelsoCtx) -> bool:
  root = ctx.config.backups_root
  where = root if root.exists() else root.parent
  kelso_device = ctx.config.kelso_root.resolve().stat().st_dev
  return where.resolve().stat().st_dev == kelso_device


def destination(ctx: KelsoCtx) -> Path:
  # A dangling backups/ link means its disk is gone; writing would fill the root.
  problem = destination_problem(ctx)
  if problem:
    raise ValueError(problem)
  root = ctx.config.backups_root
  root.mkdir(exist_ok=True)
  return root.resolve()


def repository(ctx: KelsoCtx) -> Restic:
  seed = read_keyfile(ctx.config.master_keyfile).seed
  if seed is None:
    raise ValueError(
      "There is no recovery phrase, so there is no key to encrypt backups with. "
      "Make one with `kelso secret rekey`."
    )
  return Restic(
    destination(ctx),
    backup_password_from(seed),
    ctx.config.temp_root / "restic-cache",
    skip_noatime=ctx.config.docker_in_vm,
  )


def create_repository(ctx: KelsoCtx, restic: Restic) -> bool:
  # Two inits racing on one folder each write a key; restic then reads some
  # snapshots with the wrong one.
  with ctx.kelso_lock("create the backup repository"):
    return restic.init()


SPACE_HEADROOM_FACTOR = 2
MIN_FREE_BYTES = 100 * 1024 * 1024


def free_bytes(path: Path) -> int:
  return shutil.disk_usage(path).free


def _recorded_app_bytes(
  ctx: KelsoCtx, app: AppID, bulk_names: Iterable[str]
) -> int | None:
  expected = [
    *((DATA, name) for name in _volume_dirs(ctx, app, DATA)),
    *((BULK, name) for name in bulk_names),
  ]
  gauges = ctx.read_gauges(f"volume_size_bytes/{app}/")
  total = 0
  for kind, name in expected:
    entry = gauges.get(f"gauge/volume_size_bytes/{app}/{kind}/{name}")
    if entry is None:
      return None
    total += int(float(entry.value))
  bundle = ctx.loaded_paths(app).bundle_path_in_run
  if bundle.is_dir():
    total += path_size(bundle)
  config = ctx.config.app_config_path(app)
  if config.is_file():
    total += config.stat().st_size
  return total


def refuse_without_space(
  restic: Restic,
  sources: dict[Path, str],
  what: str,
  *,
  estimated_bytes: int | None = None,
) -> None:
  free = free_bytes(restic.repo)
  if estimated_bytes is not None and free >= max(
    estimated_bytes * SPACE_HEADROOM_FACTOR, MIN_FREE_BYTES
  ):
    return
  needed = restic.added_by(sources)
  if needed > free:
    raise ValueError(
      f"Not enough space to {what}: it would add up to {fmt_size(needed)} to "
      f"{restic.repo}, which has {fmt_size(free)} free. Free some space there, "
      f"or delete old backups with `kelso backup delete`."
    )


def next_backup_at(ctx: KelsoCtx, *, since: datetime) -> datetime | None:
  return _next_after(ctx, ctx.kelso_db.last_backup_run(SCHEDULED), since)


def _next_after(
  ctx: KelsoCtx, last: dict[str, Any] | None, since: datetime
) -> datetime | None:
  if ctx.config.backup_schedule is None:
    return None
  anchor = _local(last["time"]) if last is not None else since
  return CronSchedule.parse(ctx.config.backup_schedule).next_after(anchor)


def _local(stamp: str) -> datetime:
  return datetime.fromisoformat(stamp).astimezone().replace(tzinfo=None)


def now() -> datetime:
  return datetime.now(UTC)


def stamp(at: datetime) -> str:
  return at.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def run_id() -> str:
  return now().strftime("%Y%m%d-%H%M%S")


def refuse_same_second(restic: Restic, run: str, app: AppID | None = None) -> None:
  if not restic.exists():
    return
  tags = {"run": run, **({"app": str(app)} if app is not None else {})}
  if restic.snapshots(tags):
    raise ValueError(
      f"There is already a backup {run}, taken within this second; no action taken."
    )


def backed_up_apps(ctx: KelsoCtx) -> list[AppID]:
  ids = set(ctx.config.app_config_ids())
  data_root = ctx.config.volume_roots[DATA]
  if data_root.is_dir():
    ids |= {
      entry.name
      for entry in data_root.iterdir()
      if entry.is_dir() and any(v.is_dir() for v in entry.iterdir())
    }
  return [AppID(raw) for raw in sorted(ids)]


def _skip_dev(ctx: KelsoCtx, app: AppID, reason: str) -> bool:
  if ctx.dev_source(app) is None:
    return False
  if reason != SCHEDULED:
    label = {
      UPDATE: "automatic pre-deploy ",
      PRE_RESTORE: "automatic pre-restore ",
    }.get(reason, "")
    logger.info("Note: Skipping %sbackup of %s in development mode.", label, app)
  return True


def _volume_dirs(ctx: KelsoCtx, app: AppID, kind: str) -> dict[str, Path]:
  root = ctx.config.volume_roots[kind] / app
  if not root.is_dir():
    return {}
  return {entry.name: entry for entry in sorted(root.iterdir()) if entry.is_dir()}


def _volume_sources(
  ctx: KelsoCtx, app: AppID, kind: str, bulk: Set[str] = frozenset()
) -> dict[Path, str]:
  # Folders can outlive their manifest entries.
  return {
    path: f"{APP_ROOT}/{app}/{kind}/{name}"
    for name, path in _volume_dirs(ctx, app, kind).items()
    if volume_backup(kind, name, bulk).included
  }


def app_sources(ctx: KelsoCtx, app: AppID) -> dict[Path, str]:
  base = f"{APP_ROOT}/{app}"
  sources = _volume_sources(ctx, app, DATA)
  bundle = ctx.loaded_paths(app).bundle_path_in_run
  if bundle.is_dir():
    sources[bundle] = f"{base}/app_bundle"
  config = ctx.config.app_config_path(app)
  if config.is_file():
    sources[config] = f"{base}/config.logtab"
  return sources


def bulk_sources(ctx: KelsoCtx, app: AppID) -> dict[Path, str]:
  store = ctx.existing_app_store(app)
  if store is None:
    return {}
  return _volume_sources(ctx, app, BULK, store.backed_up_bulk())


LINKS_FILE = f"{STATE_ROOT}/links.toml"


def root_links(ctx: KelsoCtx) -> dict[str, str]:
  root = ctx.config.kelso_root
  named = [f"volumes/{kind}" for kind in ctx.config.volume_roots]
  named.append("backups")
  named += sorted(
    entry.name
    for entry in root.iterdir()
    if entry.is_symlink() and entry.name not in named
  )
  return {
    name: str((root / name).readlink()) if (root / name).is_symlink() else ""
    for name in named
    if (root / name).exists() or (root / name).is_symlink()
  }


def links_toml(ctx: KelsoCtx) -> str:
  lines = [
    "# Where the kelso root's links pointed when this backup was taken.",
    '# "" is a plain directory in the root.',
    f'kelso_root = "{ctx.config.kelso_root}"',
    "",
    "[links]",
  ]
  lines += [f'"{name}" = "{target}"' for name, target in root_links(ctx).items()]
  return "\n".join(lines) + "\n"


def state_sources(ctx: KelsoCtx) -> dict[Path, str]:
  config = ctx.config
  sources = {
    config.config_path: f"{STATE_ROOT}/config.toml",
    config.kelsodb_path: f"{STATE_ROOT}/kelsodb.logtab",
    config.app_config_root: f"{STATE_ROOT}/apps",
    config.repos[LOCAL_REPO].path: f"{STATE_ROOT}/repos/{LOCAL_REPO}",
  }
  return {host: guest for host, guest in sources.items() if host.exists()}


def _state_exclusions(ctx: KelsoCtx) -> list[str]:
  # Host snapshots also carry app settings and the local repo.
  local = ctx.config.repos[LOCAL_REPO].path.resolve()
  excluded = []
  for app in sorted(ctx.config.app_config_ids()):
    source = ctx.dev_source(app)
    if source is None:
      continue
    excluded.append(f"{STATE_ROOT}/apps/{app}.logtab")
    if source.is_relative_to(local):
      excluded.append(f"{STATE_ROOT}/repos/{LOCAL_REPO}/{source.relative_to(local)}")
  return excluded


def _version(ctx: KelsoCtx, app: AppID) -> str:
  try:
    spec = ctx.loaded_spec(app)
  except ValueError:
    spec = None
  if spec is not None:
    return spec.version
  store = ctx.existing_app_store(app)
  return str(store.get_meta("loaded_version") or "") if store else ""


def backup_app(
  app: AppID,
  ctx: KelsoCtx,
  restic: Restic | None = None,
  *,
  reason: str,
  run: str | None = None,
) -> str | None:
  # Imported here: lifecycle imports this module for update and restore.
  from kelso.lib.lifecycle.run import start, stop

  by = f"back up {app}"
  with ctx.app_lock(app, by):
    if _skip_dev(ctx, app, reason):
      return None
    if restic is None:
      restic = repository(ctx)
      create_repository(ctx, restic)
    if run is None:
      run = run_id()
      refuse_same_second(restic, run, app)
    tags = {
      "kelso_id": ctx.kelso_id(),
      "app": str(app),
      "version": _version(ctx, app),
      "reason": reason,
      "run": run,
    }
    bulk = bulk_sources(ctx, app)
    bulk_names = [guest.rsplit("/", 1)[-1] for guest in bulk.values()]
    refuse_without_space(
      restic,
      {**app_sources(ctx, app), **bulk},
      by,
      estimated_bytes=_recorded_app_bytes(ctx, app, bulk_names),
    )
    running = False
    if ctx.is_loaded(app):
      with ctx.kelso_lock(by):
        running = bool(ctx.run_state(app).running_count)
        if running:
          stop(app, ctx)
    try:
      restic.backup(
        app_sources(ctx, app), {**tags, "part": DATA}, what=f"back up {app}"
      )
    finally:
      if running:
        with ctx.kelso_lock(by):
          start(app, ctx)

    # Written once and read while the app runs: nothing is gained by stopping.
    if bulk:
      restic.backup(bulk, {**tags, "part": BULK}, what=f"back up {app}'s bulk volumes")
    if reason == UPDATE:
      forget_expired(ctx, restic, prune=False)
    return run


def backup_state(ctx: KelsoCtx, restic: Restic, *, reason: str, run: str) -> str:
  tags = {
    "kelso_id": ctx.kelso_id(),
    STATE: "kelso",
    "reason": reason,
    "run": run,
  }
  scratch = ctx.config.temp_root / "backup-state"
  scratch.mkdir(parents=True, exist_ok=True)
  links = scratch / "links.toml"
  with ctx.kelso_lock("back up kelso's state"):
    links.write_text(links_toml(ctx))
    try:
      sources = {**state_sources(ctx), links: LINKS_FILE}
      return restic.backup(
        sources, tags, what="back up kelso's own state", exclude=_state_exclusions(ctx)
      )
    finally:
      links.unlink(missing_ok=True)


def run_backups(
  ctx: KelsoCtx, *, reason: str, apps: Iterable[AppID] | None = None
) -> RunResult | None:
  if reason == SCHEDULED and ctx.config.dev_mode:
    logger.info("Scheduled backups are paused by dev_mode.")
    return None
  if apps is not None:
    # Avoid creating a repository for a request that will do nothing.
    apps = [app for app in apps if not _skip_dev(ctx, app, reason)]
    if not apps:
      return None
  result = RunResult(run=run_id())
  everything = apps is None

  def record(*, finished: bool) -> None:
    run = {
      "run": result.run,
      "time": stamp(now()),
      "reason": reason,
      "everything": everything,
      "finished": finished,
      "backed_up": result.backed_up,
      "failed": result.failed,
    }
    ctx.kelso_db.record_backup_run(run, succeeded=succeeded(run))

  def could_not_start(e: Exception) -> None:
    result.failed.append(str(e))
    record(finished=True)

  try:
    restic = repository(ctx)
  except Exception as e:
    could_not_start(e)
    raise
  refuse_same_second(restic, result.run)
  try:
    result.created = create_repository(ctx, restic)
  except Exception as e:
    could_not_start(e)
    raise
  record(finished=False)
  for app in backed_up_apps(ctx) if apps is None else apps:
    try:
      if backup_app(app, ctx, restic, reason=reason, run=result.run):
        result.backed_up.append(str(app))
    except Exception as e:
      logger.error("could not back up %s: %s", app, e)
      result.failed.append(f"{app}: {e}")

  if everything:
    # Recorded again before kelsodb is backed up, so a kelso restored from
    # this run says this run was its last; the restore marks it finished.
    record(finished=False)
    try:
      backup_state(ctx, restic, reason=reason, run=result.run)
    except Exception as e:
      logger.error("could not back up kelso's state: %s", e)
      result.failed.append(f"kelso's state: {e}")
  for what, step in (
    ("forget expired backups", lambda: forget_expired(ctx, restic)),
    ("repository check", restic.check),
  ):
    try:
      step()
    except Exception as e:
      logger.error("%s failed: %s", what, e)
      result.failed.append(f"{what}: {e}")
  record(finished=True)
  return result


def mark_restored_run(ctx: KelsoCtx, run: str) -> None:
  last = ctx.kelso_db.last_backup_run()
  if last is None or last["run"] != run or last.get("finished"):
    return
  done = {**last, "finished": True}
  ctx.kelso_db.record_backup_run(done, succeeded=succeeded(done))


def succeeded(run: dict[str, Any]) -> bool:
  return bool(run.get("finished")) and not run["failed"]


def run_failures(run: dict[str, Any]) -> list[str]:
  return [*run["failed"], *([] if run.get("finished") else ["it did not finish"])]


@dataclass(frozen=True)
class BackupHealth:
  destination: Path | None
  problem: str | None
  # None when there is no schedule or dev_mode pauses it.
  schedule: str | None
  paused: bool
  next_at: datetime | None
  last_run: dict[str, Any] | None
  last_scheduled: dict[str, Any] | None
  last_scheduled_ok: dict[str, Any] | None

  @property
  def overdue(self) -> bool:
    return self.next_at is not None and self.next_at <= datetime.now()

  @property
  def scheduled_failures(self) -> list[str]:
    if self.schedule is None or self.last_scheduled is None:
      return []
    return run_failures(self.last_scheduled)


def backup_health(ctx: KelsoCtx) -> BackupHealth:
  config, db = ctx.config, ctx.kelso_db
  problem = destination_problem(ctx)
  last_scheduled = db.last_backup_run(SCHEDULED)
  return BackupHealth(
    destination=None if problem else config.backups_root.resolve(),
    problem=problem,
    schedule=config.backup_schedule,
    paused=config.dev_mode,
    next_at=_next_after(ctx, last_scheduled, datetime.now()),
    last_run=db.last_backup_run(),
    last_scheduled=last_scheduled,
    last_scheduled_ok=db.last_backup_run(SCHEDULED, succeeded=True),
  )


def backups(restic: Restic, app: AppID | None = None) -> list[Backup]:
  found: dict[tuple[str, str], Backup] = {}
  tags = {"app": str(app)} if app is not None else None
  for snap in restic.snapshots(tags):
    if "app" not in snap.tags:
      continue
    key = (snap.tags["app"], snap.tags.get("run", snap.id))
    backup = found.get(key)
    if backup is None:
      backup = found[key] = Backup(
        app=AppID(snap.tags["app"]),
        run=snap.tags.get("run", snap.id[:8]),
        time=snap.time,
        reason=snap.tags.get("reason", ""),
        version=snap.tags.get("version", ""),
        kelso_id=snap.tags.get("kelso_id", ""),
        snapshots={},
      )
    backup.snapshots[snap.tags.get("part", DATA)] = snap.id
    found[key] = replace(backup, size=backup.size + snap.size)
  return sorted(found.values(), key=lambda b: b.run)


def delete(restic: Restic, backup: Backup) -> None:
  restic.forget(backup.snapshots.values(), what=f"delete backup {backup.id}")
  restic.prune()


def state_backups(restic: Restic) -> list[Snapshot]:
  return [s for s in restic.snapshots({STATE: "kelso"})]


def expired(backups_: list[Backup], keep: BackupKeep) -> list[Backup]:
  newest_first = sorted(backups_, key=lambda b: b.run, reverse=True)
  kept: set[str] = set()

  scheduled = [b for b in newest_first if b.reason == SCHEDULED]
  for count, period in (
    (keep.daily, "%Y-%m-%d"),
    (keep.weekly, "%G-%V"),
    (keep.monthly, "%Y-%m"),
  ):
    seen: list[str] = []
    for backup in scheduled:
      bucket = datetime.fromisoformat(backup.time).strftime(period)
      if bucket in seen:
        continue
      if len(seen) == count:
        break
      seen.append(bucket)
      kept.add(backup.run)

  for reason, count in ((MANUAL, keep.manual), (UPDATE, 1), (PRE_RESTORE, 1)):
    of_reason = [b for b in newest_first if b.reason == reason]
    kept |= {b.run for b in of_reason[:count]}

  return [b for b in backups_ if b.run not in kept]


def forget_expired(ctx: KelsoCtx, restic: Restic, *, prune: bool = True) -> int:
  keep = ctx.config.backup.keep
  by_owner: dict[str, list[Backup]] = {}
  for backup in backups(restic):
    by_owner.setdefault(str(backup.app), []).append(backup)
  for snap in state_backups(restic):
    by_owner.setdefault("", []).append(
      Backup(
        app=None,
        run=snap.tags.get("run", snap.id),
        time=snap.time,
        reason=snap.tags.get("reason", ""),
        version="",
        kelso_id=snap.tags.get("kelso_id", ""),
        snapshots={STATE: snap.id},
      )
    )

  doomed = [
    snap_id
    for owned in by_owner.values()
    for backup in expired(owned, keep)
    for snap_id in backup.snapshots.values()
  ]
  if doomed:
    restic.forget(doomed, what="forget expired backups")
    if prune:
      restic.prune()
  return len(doomed)
