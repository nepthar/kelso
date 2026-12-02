import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from logging import getLogger
from pathlib import Path

from kelso.lib.apps import AppID
from kelso.lib.config import BackupKeep
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.kelso import KelsoCtx
from kelso.lib.recovery import backup_password_from, read_keyfile
from kelso.lib.repo import LOCAL_REPO
from kelso.lib.restic import Restic, Snapshot
from kelso.lib.util import fmt_size, path_size

logger = getLogger("kelso.backup")

# Why a backup was taken. Retention treats each differently: scheduled ones
# thin out by age, the rest are kept by count, and the two kelso takes on its
# own -- before an update, before a restore -- never push yours out.
SCHEDULED = "scheduled"
MANUAL = "manual"
UPDATE = "update"
PRE_RESTORE = "pre-restore"

DATA = "data"
BULK = "bulk"

# The tag kelso's own state is backed up under, in place of `app`.
STATE = "state"

APP_ROOT = "/kelso/app"
STATE_ROOT = "/kelso/state"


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
  # The repository was created by this run: the moment to say what opens it.
  created: bool = False
  backed_up: list[str] = field(default_factory=list)
  # "<app>: <what went wrong>" for each app this run could not back up.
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
  if problem := destination_problem(ctx):
    raise ValueError(problem)
  ctx.config.backups_root.mkdir(exist_ok=True)
  return ctx.config.backups_root.resolve()


def repository(ctx: KelsoCtx) -> Restic:
  seed = read_keyfile(ctx.config.master_keyfile).seed
  if seed is None:
    raise ValueError(
      "There is no recovery phrase, so there is no key to encrypt backups with. "
      "Make one with `kelso secret rekey`."
    )
  cache = ctx.config.temp_root / "restic-cache"
  return Restic(destination(ctx), backup_password_from(seed), cache)


def create_repository(ctx: KelsoCtx, restic: Restic) -> bool:
  # Two inits racing on one folder each write a key; restic then reads some
  # snapshots with the wrong one.
  with ctx.kelso_lock("create the backup repository"):
    return restic.init()


SPACE_HEADROOM_FACTOR = 2
MIN_FREE_BYTES = 100 * 1024 * 1024


def free_bytes(path: Path) -> int:
  return shutil.disk_usage(path).free


def refuse_without_space(
  restic: Restic,
  sources: dict[Path, str],
  what: str,
  *,
  estimated_bytes: int | None = None,
) -> None:
  free = free_bytes(restic.repo)
  enough = max((estimated_bytes or 0) * SPACE_HEADROOM_FACTOR, MIN_FREE_BYTES)
  if estimated_bytes is not None and free >= enough:
    return
  needed = restic.added_by(sources)
  if needed > free:
    raise ValueError(
      f"Not enough space to {what}: it would add up to {fmt_size(needed)} to "
      f"{restic.repo}, which has {fmt_size(free)} free. Free some space there, "
      f"or delete old backups with `kelso backup delete`."
    )


def next_backup_at(ctx: KelsoCtx, *, since: datetime) -> datetime | None:
  """When the next scheduled backup is due, in naive local time; None if never."""
  if ctx.config.backup.schedule is None:
    return None
  last = ctx.kelso_db.last_backup_run(SCHEDULED)
  if last is not None:
    since = datetime.fromisoformat(last["time"]).astimezone().replace(tzinfo=None)
  return CronSchedule.parse(ctx.config.backup.schedule).next_after(since)


def now() -> datetime:
  return datetime.now(UTC)


def _stamp() -> str:
  return now().isoformat(timespec="seconds").replace("+00:00", "Z")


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


# --- what an app's backup holds ------------------------------------------------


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


def _volume_dirs(ctx: KelsoCtx, app: AppID, kind: str) -> dict[str, Path]:
  root = ctx.config.volume_roots[kind] / app
  if not root.is_dir():
    return {}
  return {entry.name: entry for entry in sorted(root.iterdir()) if entry.is_dir()}


def app_sources(ctx: KelsoCtx, app: AppID) -> dict[Path, str]:
  base = f"{APP_ROOT}/{app}"
  sources = {
    path: f"{base}/{DATA}/{name}" for name, path in _volume_dirs(ctx, app, DATA).items()
  }
  sources[ctx.loaded_paths(app).bundle_path_in_run] = f"{base}/app_bundle"
  sources[ctx.config.app_config_path(app)] = f"{base}/config.logtab"
  return {host: guest for host, guest in sources.items() if host.exists()}


def bulk_sources(ctx: KelsoCtx, app: AppID) -> dict[Path, str]:
  store = ctx.existing_app_store(app)
  if store is None:
    return {}
  wanted = store.backed_up_bulk()
  return {
    path: f"{APP_ROOT}/{app}/{BULK}/{name}"
    for name, path in _volume_dirs(ctx, app, BULK).items()
    if name in wanted
  }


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


# --- taking backups --------------------------------------------------------------


def backup_app(
  app: AppID, ctx: KelsoCtx, restic: Restic, *, reason: str, run: str
) -> Backup:
  # Imported here: lifecycle imports this module for update and restore.
  from kelso.lib.lifecycle.run import start, stop

  try:
    spec = ctx.loaded_spec(app)
  except ValueError:
    spec = None
  store = ctx.existing_app_store(app)
  recorded = str(store.get_meta("loaded_version") or "") if store else ""
  version = spec.version if spec is not None else recorded
  kelso_id = ctx.kelso_db.kelso_id()
  tags = {"kelso_id": kelso_id, "app": str(app), "version": version}
  tags |= {"reason": reason, "run": run}
  by = f"back up {app}"
  snapshots: dict[str, str] = {}
  with ctx.app_lock(app, by):
    sources, bulk = app_sources(ctx, app), bulk_sources(ctx, app)
    # The last sizes recorded, when every volume has one; without, restic measures.
    gauges = ctx.read_gauges(f"volume_size_bytes/{app}/")
    kinds = (f"{APP_ROOT}/{app}/{DATA}/", f"{APP_ROOT}/{app}/{BULK}/")
    volumes = {g for g in (*sources.values(), *bulk.values()) if g.startswith(kinds)}
    sizes = [
      gauges.get("gauge/volume_size_bytes" + g.removeprefix(APP_ROOT)) for g in volumes
    ]
    estimate = None
    if all(sizes):
      rest = [path for path, guest in sources.items() if guest not in volumes]
      estimate = sum(int(float(e.value)) for e in sizes) + sum(map(path_size, rest))
    refuse_without_space(restic, {**sources, **bulk}, by, estimated_bytes=estimate)
    running = False
    if ctx.is_loaded(app):
      with ctx.kelso_lock(by):
        running = bool(ctx.run_state(app).running_count)
        if running:
          stop(app, ctx)
    try:
      snapshots[DATA] = restic.backup(
        app_sources(ctx, app), {**tags, "part": DATA}, what=by
      )
    finally:
      if running:
        with ctx.kelso_lock(by):
          start(app, ctx)
    # Written once and read while the app runs: nothing is gained by stopping.
    if bulk:
      snapshots[BULK] = restic.backup(
        bulk, {**tags, "part": BULK}, what=f"back up {app}'s bulk volumes"
      )
  return Backup(app, run, _stamp(), reason, version, kelso_id, snapshots)


def backup_state(ctx: KelsoCtx, restic: Restic, *, reason: str, run: str) -> str:
  config = ctx.config
  tags = {"kelso_id": ctx.kelso_db.kelso_id(), STATE: "kelso"}
  tags |= {"reason": reason, "run": run}
  scratch = config.temp_root / "backup-state"
  scratch.mkdir(parents=True, exist_ok=True)
  links = scratch / "links.toml"
  with ctx.kelso_lock("back up kelso's state"):
    lines = [
      "# Where the kelso root's links pointed when this backup was taken.",
      '# "" is a plain directory in the root.',
      f'kelso_root = "{config.kelso_root}"',
      "",
      "[links]",
      *(f'"{name}" = "{target}"' for name, target in root_links(ctx).items()),
    ]
    links.write_text("\n".join(lines) + "\n")
    sources = {
      config.config_path: f"{STATE_ROOT}/config.toml",
      config.kelsodb_path: f"{STATE_ROOT}/kelsodb.logtab",
      config.app_config_root: f"{STATE_ROOT}/apps",
      config.repos[LOCAL_REPO].path: f"{STATE_ROOT}/repos/{LOCAL_REPO}",
      links: LINKS_FILE,
    }
    sources = {host: guest for host, guest in sources.items() if host.exists()}
    try:
      return restic.backup(sources, tags, what="back up kelso's own state")
    finally:
      links.unlink(missing_ok=True)


def run_backups(
  ctx: KelsoCtx, *, reason: str, apps: Iterable[AppID] | None = None
) -> RunResult:
  restic = repository(ctx)
  run = run_id()
  refuse_same_second(restic, run)
  result = RunResult(run=run, created=create_repository(ctx, restic))
  everything = apps is None
  for app in backed_up_apps(ctx) if apps is None else list(apps):
    try:
      backup_app(app, ctx, restic, reason=reason, run=run)
      result.backed_up.append(str(app))
    except Exception as e:
      logger.error("could not back up %s: %s", app, e)
      result.failed.append(f"{app}: {e}")

  def record() -> None:
    failed = [failure[:120] for failure in result.failed]
    record = {"run": run, "time": _stamp(), "reason": reason, "everything": everything}
    ctx.kelso_db.record_backup_run(
      record | {"backed_up": result.backed_up, "failed": failed}
    )

  if everything:
    # Recorded before kelsodb is backed up as well as after, so a kelso
    # restored from this run says this run was its last.
    record()
    try:
      backup_state(ctx, restic, reason=reason, run=run)
    except Exception as e:
      logger.error("could not back up kelso's state: %s", e)
      result.failed.append(f"kelso's state: {e}")
  forget_expired(ctx, restic)
  try:
    restic.check()
  except Exception as e:
    logger.error("the backup repository failed its check: %s", e)
    result.failed.append(f"repository check: {e}")
  record()
  return result


# --- listing and retention ----------------------------------------------------


def backups(restic: Restic, app: AppID | None = None) -> list[Backup]:
  found: dict[tuple[str, str], Backup] = {}
  for snap in restic.snapshots({"app": str(app)} if app is not None else None):
    if "app" not in snap.tags:
      continue
    key = (snap.tags["app"], snap.tags.get("run", snap.id))
    backup = found.get(key) or _backup_of(snap, AppID(snap.tags["app"]))
    backup.snapshots[snap.tags.get("part", DATA)] = snap.id
    found[key] = replace(backup, size=backup.size + snap.size)
  return sorted(found.values(), key=lambda b: b.run)


def delete(restic: Restic, backup: Backup) -> None:
  restic.forget(backup.snapshots.values(), what=f"delete backup {backup.id}")
  restic.prune()


def state_backups(restic: Restic) -> list[Snapshot]:
  return restic.snapshots({STATE: "kelso"})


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
  by_owner: dict[str, list[Backup]] = {}
  for backup in backups(restic):
    by_owner.setdefault(str(backup.app), []).append(backup)
  for snap in state_backups(restic):
    state = replace(_backup_of(snap, None), snapshots={STATE: snap.id})
    by_owner.setdefault("", []).append(state)
  doomed = [
    snap_id
    for owned in by_owner.values()
    for backup in expired(owned, ctx.config.backup.keep)
    for snap_id in backup.snapshots.values()
  ]
  if doomed:
    restic.forget(doomed, what="forget expired backups")
    if prune:
      restic.prune()
  return len(doomed)


def _backup_of(snap: Snapshot, app: AppID | None) -> Backup:
  tags = snap.tags
  return Backup(
    app=app,
    run=tags.get("run", snap.id[:8] if app else snap.id),
    time=snap.time,
    reason=tags.get("reason", ""),
    version=tags.get("version", ""),
    kelso_id=tags.get("kelso_id", ""),
    snapshots={},
  )
