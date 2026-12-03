import os
import shlex
import shutil
import tomllib
from dataclasses import dataclass, field
from logging import getLogger
from pathlib import Path
from typing import Literal

from kelso.lib import kproxy
from kelso.lib import repo as repo_lib
from kelso.lib.apps import AppID, record_app_action
from kelso.lib.backup import (
  APP_ROOT,
  BULK,
  DATA,
  LINKS_FILE,
  PRE_RESTORE,
  STATE_ROOT,
  Backup,
  backup_app,
  backup_password_from,
  backups,
  refuse_same_second,
  root_links,
  run_id,
  state_backups,
)
from kelso.lib.config import load_config_file
from kelso.lib.crypto import FernetCryptoEngine
from kelso.lib.docker import (
  DockerError,
  DockerImage,
  container_images,
  list_images,
  remove_image,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.loading import (
  ROOTFS_IMAGE,
  container_recovery_message,
  materialize,
  remove_as_root,
  run_as_root,
  take_down_routes,
)
from kelso.lib.lifecycle.run import stop
from kelso.lib.metric import record_app_volume_sizes
from kelso.lib.observations import AppObservation, observe
from kelso.lib.recovery import master_key_at, read_keyfile
from kelso.lib.repo import LOCAL_REPO
from kelso.lib.restic import RESTIC_IMAGE, WRONG_PASSWORD, Restic, ResticError
from kelso.lib.run_layout import AppRunData
from kelso.lib.spec import AppSpec

logger = getLogger("kelso.lifecycle")


# Deleting config while keeping data regenerates an app's secrets against a
# database initialised with the old ones, and it comes back as an app that no
# longer starts. So config only ever goes with the data, in PURGE.
RemovalMode = Literal["unload", "rm", "temp", "reset", "purge"]

# Stop it and remove the loaded copy under var/run. Nothing else.
UNLOAD: RemovalMode = "unload"
# Of a stopped app: the loaded copy, and its temp and logs volumes.
RM: RemovalMode = "rm"
# Of a stopped app: empty its temp and logs volumes. It stays loaded.
TEMP: RemovalMode = "temp"
# Of a stopped app: the loaded copy and every volume, keeping its config, so it
# next starts as if just loaded.
RESET: RemovalMode = "reset"
# Of a stopped app: everything kelso holds for it -- the loaded copy, every
# volume, its config and secrets, and its routes and host ports.
PURGE: RemovalMode = "purge"

TEMP_KINDS = ("temp", "logs")
_ALL_KINDS = ("data", "bulk", "temp", "logs")

_ACTIONS: dict[str, str] = {
  UNLOAD: "unloaded",
  RM: "removed",
  TEMP: "cleared-temp",
  RESET: "reset",
  PURGE: "purged",
}


@dataclass(frozen=True)
class RemovalPlan:
  app_id: AppID
  mode: RemovalMode
  # The loaded copy, when this mode unloads.
  run_path: Path | None
  config_path: Path | None
  # Deleted outright, or emptied in place for a mode that leaves the app loaded:
  # its bind mounts must still resolve.
  volume_paths: tuple[Path, ...]
  host_paths: tuple[Path, ...]
  # Containers to take down first: a running app for unload, leftover stopped
  # ones for anything that removes the loaded copy.
  stop_first: bool

  @property
  def purges(self) -> bool:
    return self.mode == PURGE

  @property
  def empties(self) -> bool:
    return self.mode == TEMP


def removal_plan(app_id: AppID, ctx: KelsoCtx, *, mode: RemovalMode) -> RemovalPlan:
  state = ctx.run_state(app_id)
  if state.containers and not state.compose_exists:
    raise ValueError(container_recovery_message(app_id, ctx))
  if mode != UNLOAD and state.running_count:
    raise ValueError(f"App {app_id} is running; run `kelso stop {app_id}` first")

  host_paths: tuple[Path, ...] = ()
  config_path = ctx.config.app_config_path(app_id)
  if config_path.is_file():
    binds = ctx.app_store(app_id).list_binds()
    host_paths = tuple(
      ctx.config.host_volumes[tag].path
      for tag in binds.values()
      if tag in ctx.config.host_volumes
    )

  kinds = {UNLOAD: (), RM: TEMP_KINDS, TEMP: TEMP_KINDS}.get(mode, _ALL_KINDS)
  roots = ctx.config.volume_roots
  volumes = tuple(roots[k] / app_id for k in kinds if (roots[k] / app_id).is_dir())
  unloads = mode in (UNLOAD, RM, RESET, PURGE)

  return RemovalPlan(
    app_id=app_id,
    mode=mode,
    run_path=state.run_path if unloads else None,
    config_path=config_path if mode == PURGE and config_path.is_file() else None,
    volume_paths=volumes,
    host_paths=host_paths,
    stop_first=unloads and state.compose_exists and bool(state.containers),
  )


def rm(plan: RemovalPlan, ctx: KelsoCtx) -> None:
  app_id = plan.app_id
  with ctx.locked(f"{plan.mode} {app_id}", app_id):
    if plan.stop_first:
      logger.info("Stopping %s", app_id)
      stop(app_id, ctx)

    if plan.run_path is not None:
      take_down_routes(app_id, ctx)

    if plan.run_path is not None and plan.run_path.exists():
      shutil.rmtree(plan.run_path)
      logger.info("Removed run directory %s", plan.run_path)

    if plan.config_path is not None and plan.config_path.is_file():
      plan.config_path.unlink()
      logger.info("Removed config %s", plan.config_path)

    if plan.empties:
      _empty_volumes(app_id, plan.volume_paths)
    else:
      _remove_volumes(app_id, plan.volume_paths)

    if plan.purges:
      ctx.kelso_db.purge_app(app_id)

    # The activity log outlives the app on purpose, so close it out rather than
    # leaving the trail ending at whatever happened before the removal.
    record_app_action(_ACTIONS[plan.mode], app_id, ctx)


def _remove_volumes(app_id: AppID, paths: tuple[Path, ...]) -> None:
  existing = [path.resolve() for path in paths if path.is_dir()]
  if not existing:
    return
  run_as_root(
    f"remove the volumes of {app_id}",
    "rm -rf -- " + " ".join(shlex.quote(str(path)) for path in existing),
    [path.parent for path in existing],
  )
  for path in existing:
    logger.info("Removed volume %s", path)


def _empty_volumes(app_id: AppID, paths: tuple[Path, ...]) -> None:
  volumes = [
    volume.resolve()
    for path in paths
    if path.is_dir()
    for volume in path.iterdir()
    if volume.is_dir() and not volume.is_symlink()
  ]
  if volumes:
    run_as_root(
      f"empty the volumes of {app_id}",
      "find " + " ".join(shlex.quote(str(v)) for v in volumes) + " -mindepth 1 -delete",
      volumes,
    )
  for path in paths:
    logger.info("Emptied volumes in %s", path)


Kind = Literal["incomplete restore", "image", "temp and logs", "routes"]


@dataclass(frozen=True)
class Reclaim:
  kind: Kind
  app: AppID | None
  target: Path | DockerImage | None
  # None when nothing has measured it.
  size: int | None

  @property
  def detail(self) -> str:
    match self.target:
      case DockerImage(refs=refs, id=image_id):
        return ", ".join(refs) or image_id
      case Path() as path:
        return str(path)
    return "port and subdomain" if self.kind == "routes" else ""


@dataclass(frozen=True)
class CleanupPlan:
  items: tuple[Reclaim, ...]
  # The temp and logs of running apps, which are left alone.
  skipped: tuple[Reclaim, ...] = ()

  @property
  def size(self) -> int:
    return sum(item.size or 0 for item in self.items)


# What a cleanup takes: what nothing needs any more, or the temp and logs
# volumes of stopped apps.
UNUSED = "unused"
TEMP_AND_LOGS = "temp"
What = Literal["unused", "temp"]


def cleanup_plan(ctx: KelsoCtx, what: What, *, app: AppID | None = None) -> CleanupPlan:
  return _cleanup_plan(ctx, what, ctx.observations(), app)


def cleanup_plans(ctx: KelsoCtx) -> dict[What, CleanupPlan]:
  """Both plans, from one look at the apps."""
  observations = ctx.observations()
  return {
    what: _cleanup_plan(ctx, what, observations, None)
    for what in (UNUSED, TEMP_AND_LOGS)
  }


def _cleanup_plan(
  ctx: KelsoCtx, what: What, observations: tuple[AppObservation, ...], app: AppID | None
) -> CleanupPlan:
  if what == TEMP_AND_LOGS:
    items, skipped = _temp_and_logs(ctx, observations)
  else:
    items, skipped = _incomplete_restores(ctx), []
    items += [
      Reclaim("routes", o.app_id, None, None) for o in observations if o.orphaned_routes
    ]
    if app is None:
      items += [
        Reclaim("image", None, image, image.size) for image in _unused_images(ctx)
      ]
  if app is not None:
    items = [i for i in items if i.app == app]
    skipped = [i for i in skipped if i.app == app]
  return CleanupPlan(tuple(items), tuple(skipped))


def _temp_and_logs(
  ctx: KelsoCtx, observations: tuple[AppObservation, ...]
) -> tuple[list[Reclaim], list[Reclaim]]:
  # Listed by what is on disk; the size is the last hourly reading, if any.
  recorded = _recorded_temp_sizes(ctx)
  roots = ctx.config.volume_roots
  items: list[Reclaim] = []
  skipped: list[Reclaim] = []
  for observation in observations:
    held = observation.app_id
    if observation.loaded and any(
      _has_files(roots[kind] / held) for kind in TEMP_KINDS
    ):
      item = Reclaim("temp and logs", held, None, recorded.get(held))
      (skipped if observation.running_count else items).append(item)
  return items, skipped


def _has_files(folder: Path) -> bool:
  if not folder.is_dir():
    return False
  unreadable: list[OSError] = []
  for _, _, files in os.walk(folder, onerror=unreadable.append):
    if files:
      return True
  # A folder kelso cannot read, such as one a container made as root, may hold files.
  return bool(unreadable)


def cleanup(plan: CleanupPlan, ctx: KelsoCtx) -> None:
  for item in plan.items:
    try:
      _reclaim(item, ctx)
    except (ValueError, DockerError) as e:
      logger.warning("Skipped %s %s: %s", item.kind, item.app or item.detail, e)


def _reclaim(item: Reclaim, ctx: KelsoCtx) -> None:
  by = f"cleanup {item.kind}"
  match item:
    case Reclaim(
      kind="incomplete restore", app=AppID() as app, target=Path() as folder
    ):
      with ctx.app_lock(app, by):
        if folder.exists():
          # Restic restored it as root.
          remove_as_root(folder)
          logger.info("Removed what an interrupted restore left at %s", folder)
    case Reclaim(kind="temp and logs", app=AppID() as app):
      with ctx.locked(by, app):
        rm(removal_plan(app, ctx, mode=TEMP), ctx)
        record_app_volume_sizes(ctx, app, TEMP_KINDS)
    case Reclaim(kind="routes", app=AppID() as app):
      with ctx.locked(by, app):
        if not observe(app, ctx).orphaned_routes:
          raise ValueError("it is in use again")
        ctx.kelso_db.purge_app(app)
        logger.info("Released the routes of %s", app)
    case Reclaim(kind="image", target=DockerImage() as image):
      with ctx.kelso_lock(by):
        remove_image(image)
        logger.info("Removed image %s", item.detail)


def _incomplete_restores(ctx: KelsoCtx) -> list[Reclaim]:
  root = ctx.config.temp_root / "restore"
  if not root.is_dir():
    return []
  return [
    Reclaim("incomplete restore", AppID(entry.name), entry, None)
    for entry in sorted(root.iterdir())
    if entry.is_dir()
  ]


def _recorded_temp_sizes(ctx: KelsoCtx) -> dict[str, int]:
  sizes: dict[str, int] = {}
  for key, entry in ctx.metrics_log.scan("gauge/volume_size_bytes/").items():
    _, _, app, kind, _ = key.split("/", 4)
    if kind in TEMP_KINDS:
      sizes[app] = sizes.get(app, 0) + int(float(entry.value))
  return sizes


def _unused_images(ctx: KelsoCtx) -> list[DockerImage]:
  # Kelso's own: the root-filesystem helper, restic (which `image ls` names by
  # tag even though kelso pins it by digest), and the current kproxy image.
  named = {_normal(ROOTFS_IMAGE), _normal(RESTIC_IMAGE.partition("@")[0])}
  if (source := kproxy.source_dir()) is not None:
    named.add(_normal(kproxy.image_tag(source)))
  for raw_id in ctx.config.run_root.iterdir() if ctx.config.run_root.is_dir() else ():
    spec = ctx.loaded_spec(raw_id.name)
    if spec is not None:
      named |= {_normal(unit.image) for unit in spec.run_units.values()}
  used = container_images()
  keep = named | {_normal(ref) for ref in used}
  # A reference pinned by digest keeps every tag of its repository.
  pinned = {ref.split("@")[0] for ref in keep if "@" in ref}

  unused = []
  for image in list_images():
    if any(ref in keep or ref.rpartition(":")[0] in pinned for ref in image.refs):
      continue
    if any(ref.removeprefix("sha256:")[:12] == image.id[:12] for ref in used):
      continue
    unused.append(image)
  return unused


def _normal(ref: str) -> str:
  for prefix in ("docker.io/library/", "docker.io/"):
    ref = ref.removeprefix(prefix)
  if "@" in ref or ":" in ref.rpartition("/")[2]:
    return ref
  return f"{ref}:latest"


@dataclass(frozen=True)
class RestorePlan:
  app_id: AppID
  backup: Backup
  run_path: Path
  config_path: Path
  # No pre-restore backup is taken when undoing the last restore, or every undo
  # would make another and chase its own tail.
  is_latest_pre_restore: bool = False


def find_backup(app: AppID, backup_id: str, restic: Restic) -> Backup:
  available = backups(restic, app)
  for backup in available:
    if backup.id == backup_id:
      return backup
  detail = "\n".join(f"  {b.id}  {b.reason}" for b in reversed(available))
  raise ValueError(
    f"No backup {backup_id} of {app}. Available:\n{detail or '  (none)'}"
  )


def restore_plan(
  app: AppID, backup_id: str, ctx: KelsoCtx, restic: Restic
) -> RestorePlan:
  backup = find_backup(app, backup_id, restic)

  # Clobbering files and data volumes out from under live containers is how a
  # restore becomes a corrupt half-state.
  if running_count := _running_count(app, ctx):
    raise ValueError(
      f"App {app} has {running_count} running Kelso-labeled container(s); "
      f"run `kelso stop {app}` first"
    )

  pre_restores = [b for b in backups(restic, app) if b.reason == PRE_RESTORE]
  return RestorePlan(
    app_id=app,
    backup=backup,
    run_path=ctx.loaded_paths(app).run_path,
    config_path=ctx.config.app_config_path(app),
    is_latest_pre_restore=bool(pre_restores) and pre_restores[-1].id == backup.id,
  )


def _replace_volumes(app: AppID, kind: str, restored: Path, ctx: KelsoCtx) -> None:
  if not restored.is_dir():
    return
  names = sorted(entry.name for entry in restored.iterdir() if entry.is_dir())
  if not names:
    return
  live_root = ctx.config.volume_roots[kind] / app
  live_root.mkdir(parents=True, exist_ok=True)

  # Containers write as root, so neither the removal nor the copy can be done
  # by this process. One `sh -c` in one container keeps it to a single step, so
  # a failure to start that container fails before anything has been deleted.
  # Targets are named under the *resolved* root: they have to match the bind
  # mount, and a target that is itself a symlink should be replaced, not
  # followed.
  root = live_root.resolve()
  targets = " ".join(shlex.quote(str(root / name)) for name in names)
  sources = " ".join(shlex.quote(str(restored.resolve() / name)) for name in names)
  script = f"set -e; rm -rf -- {targets}; cp -a -- {sources} {shlex.quote(str(root))}"
  run_as_root(f"restore the {kind} volumes of {app}", script, [live_root, restored])


def restore(
  plan: RestorePlan, ctx: KelsoCtx, restic: Restic, *, backup_first: bool = True
) -> AppRunData | None:
  app = plan.app_id
  # Not the kelso lock: restic reads and the backup below run without it.
  with ctx.app_lock(app, f"restore {app}"):
    backup = plan.backup
    scratch = ctx.config.temp_root / "restore" / str(app)
    remove_as_root(scratch)
    try:
      for part in (DATA, BULK):
        if part in backup.snapshots:
          restic.restore(backup.snapshots[part], scratch, what=f"read {app}'s backup")
      tree = scratch / APP_ROOT.lstrip("/") / str(app)
      return _restore_from(plan, tree, ctx, restic, backup_first=backup_first)
    finally:
      remove_as_root(scratch)


def _restore_from(
  plan: RestorePlan, tree: Path, ctx: KelsoCtx, restic: Restic, *, backup_first: bool
) -> AppRunData | None:
  app = plan.app_id
  if not (tree / "config.logtab").is_file():
    raise ValueError(f"Backup {plan.backup.id} of {app} holds no config; not restored")

  # Parse the backup's loaded copy before touching anything; a broken one fails
  # here with the current state intact.
  bundle = tree / "app_bundle"
  spec = AppSpec.from_file(bundle / "manifest.toml", app) if bundle.is_dir() else None

  has_state = plan.run_path.exists() or plan.config_path.exists()
  if backup_first and has_state and not plan.is_latest_pre_restore:
    try:
      run = run_id()
      refuse_same_second(restic, run, app)
      pre = backup_app(app, ctx, restic, reason=PRE_RESTORE, run=run)
    except Exception as e:
      raise ValueError(
        f"Backing up {app} before restoring failed; the restore was not started. "
        f"Fix the problem below, or pass --no-backup to skip.\n{e}"
      ) from e
    logger.info("backed up %s before restoring, as %s", app, pre.id)

  with ctx.kelso_lock(f"restore {app}"):
    # Volumes first: the step most likely to fail outright, and failing here
    # leaves the loaded copy and config untouched.
    _replace_volumes(app, DATA, tree / DATA, ctx)
    _replace_volumes(app, BULK, tree / BULK, ctx)

    plan.config_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(tree / "config.logtab", plan.config_path)
    # Taken before a rekey, its secrets are under the key current then: append
    # them again under today's.
    then = master_key_at(ctx.config.master_keyfile, plan.backup.time)
    if then and then != ctx.config.master_key:
      ctx.app_store(app).rekey_secrets(FernetCryptoEngine(then))

    if plan.run_path.exists():
      shutil.rmtree(plan.run_path)
    if spec is None:
      record_app_action("restored", app, ctx, backup=plan.backup.id)
      logger.info(
        "restored %s from backup %s; it was not loaded then", app, plan.backup.id
      )
      return None

    plan.run_path.mkdir(parents=True, mode=0o700)
    shutil.copytree(bundle, plan.run_path / "app_bundle")
    try:
      run_data, _ = materialize(spec, ctx)
    except Exception as e:
      # The volumes and loaded copy are already the backup's; only the generated
      # half is missing, which is what re-loading rebuilds.
      record_app_action("restore-failed", app, ctx)
      raise ValueError(
        f"App {app} was restored from backup {plan.backup.id}, but its compose.yml "
        f"and routes could not be rebuilt; fix the problem below and run "
        f"`kelso load {app}`.\n{e}"
      ) from e

    record_app_action("restored", app, ctx, backup=plan.backup.id)
    logger.info("restored %s from backup %s", app, plan.backup.id)
    return run_data


def _running_count(app: AppID, ctx: KelsoCtx) -> int:
  try:
    return ctx.run_state(app).running_count
  except ValueError:
    return 0


def held_apps(ctx: KelsoCtx) -> list[AppID]:
  config = ctx.config
  ids = set(config.app_config_ids())
  if config.run_root.is_dir():
    ids |= {entry.name for entry in config.run_root.iterdir() if entry.is_dir()}
  for root in config.volume_roots.values():
    if root.is_dir():
      ids |= {entry.name for entry in root.iterdir() if entry.is_dir()}
  return [AppID(raw) for raw in sorted(ids)]


# --- purge -------------------------------------------------------------------


def purge(ctx: KelsoCtx) -> list[AppID]:
  purged = []
  for app in held_apps(ctx):
    with ctx.locked(f"purge {app}", app):
      if _running_count(app, ctx):
        stop(app, ctx)
      rm(removal_plan(app, ctx, mode=PURGE), ctx)
    purged.append(app)
  scratch = ctx.config.temp_root / "restore"
  remove_as_root(scratch, "remove what earlier restores left")
  return purged


# --- restoring everything -------------------------------------------------------


@dataclass
class RecoverResult:
  kelso_id: str
  restored: list[str] = field(default_factory=list)
  # "<app>: <what went wrong>" for each app that did not come back.
  failed: list[str] = field(default_factory=list)
  # Whether backups/ now points at where the backups were restored from.
  linked: bool = False
  # Mirrored repos fetched again, and "<repo>: <error>" for those that were not.
  mirrored: list[str] = field(default_factory=list)
  unmirrored: list[str] = field(default_factory=list)


def open_backups(ctx: KelsoCtx, path: Path) -> Restic:
  seed = read_keyfile(ctx.config.master_keyfile).seed
  if seed is None:
    raise ValueError(
      "This kelso has no recovery phrase. Make it with "
      "`kelso init --with-phrase`, using the phrase the backups were made under."
    )
  if not (path / "config").is_file():
    raise ValueError(f"There is no backup repository at {path}")
  restic = Restic(
    path.resolve(), backup_password_from(seed), ctx.config.temp_root / "restic-cache"
  )
  try:
    restic.snapshots()
  except ResticError as e:
    if e.returncode == WRONG_PASSWORD:
      raise ValueError(
        f"The backups at {path} were made under a different recovery phrase. "
        f"Run `kelso secret rekey --phrase` with the phrase they were made "
        f"under, then restore again."
      ) from e
    raise
  return restic


@dataclass(frozen=True)
class Layout:
  kelso_root: str
  links: dict[str, str]
  taken: str

  def compared(self, ctx: KelsoCtx) -> list[tuple[str, str, str]]:
    """Each link's name, where it pointed when backed up, and where it points now."""
    here = root_links(ctx)
    names = [*self.links, *(n for n in here if n not in self.links)]
    return [(n, self.links.get(n, ""), here.get(n, "")) for n in names]

  def differs(self, ctx: KelsoCtx) -> bool:
    return any(
      then != now for name, then, now in self.compared(ctx) if name != "backups"
    )


def recorded_layout(ctx: KelsoCtx, path: Path) -> Layout | None:
  restic = open_backups(ctx, path)
  states = state_backups(restic)
  if not states:
    raise ValueError(f"The backups at {path} hold no backup of kelso's state")
  try:
    raw = restic.dump(states[-1].id, LINKS_FILE, what="read the backup's layout")
  except ResticError:
    return None
  parsed = tomllib.loads(raw)
  return Layout(
    kelso_root=str(parsed.get("kelso_root", "")),
    links={str(k): str(v) for k, v in parsed.get("links", {}).items()},
    taken=states[-1].time,
  )


def _copy_state(tree: Path, ctx: KelsoCtx) -> KelsoCtx:
  config = ctx.config
  shutil.copyfile(tree / "config.toml", config.config_path)
  # Paths come from the config.toml just restored, not the one init wrote.
  ctx = KelsoCtx(load_config_file(config.config_path))
  config = ctx.config

  if (tree / "kelsodb.logtab").is_file():
    shutil.copyfile(tree / "kelsodb.logtab", config.kelsodb_path)
  apps = tree / "apps"
  if apps.is_dir():
    config.app_config_root.mkdir(parents=True, exist_ok=True)
    for logtab in apps.iterdir():
      shutil.copyfile(logtab, config.app_config_root / logtab.name)
  local = tree / "repos" / LOCAL_REPO
  if local.is_dir():
    target = config.repos[LOCAL_REPO].path
    if target.exists():
      shutil.rmtree(target)
    shutil.copytree(local, target, symlinks=True)
  return ctx


def _link_backups(ctx: KelsoCtx, source: Path) -> bool:
  root = ctx.config.backups_root
  if root.resolve() == source.resolve():
    return True
  if root.is_symlink() or (root.is_dir() and any(root.iterdir())):
    return False
  if root.is_dir():
    root.rmdir()
  root.symlink_to(source.resolve())
  return True


def recover(ctx: KelsoCtx, path: Path) -> RecoverResult:
  held = held_apps(ctx)
  if held:
    raise ValueError(
      f"This kelso already holds {len(held)} app(s) ({', '.join(held)}), and "
      f"restoring everything would overwrite them. To restore one app, use "
      f"`kelso restore <app> <backup>`. To clear this kelso for a full "
      f"restore, run `kelso system purge`."
    )
  restic = open_backups(ctx, path)
  states = state_backups(restic)
  if not states:
    raise ValueError(f"The backups at {path} hold no backup of kelso's state")

  scratch = ctx.config.temp_root / "restore-state"
  try:
    remove_as_root(scratch)
    restic.restore(states[-1].id, scratch, what="read kelso's state from its backup")
    with ctx.kelso_lock("restore kelso"):
      ctx = _copy_state(scratch / STATE_ROOT.lstrip("/"), ctx)
  finally:
    remove_as_root(scratch)

  result = RecoverResult(kelso_id=states[-1].tags.get("kelso_id", ""))
  result.linked = _link_backups(ctx, path)
  _mirror_repos(ctx, result)

  newest = {}
  for backup in backups(restic):
    newest[backup.app] = backup
  for app, backup in sorted(newest.items()):
    try:
      plan = restore_plan(app, backup.id, ctx, restic)
      restore(plan, ctx, restic, backup_first=False)
      result.restored.append(str(app))
    except Exception as e:
      logger.error("could not restore %s: %s", app, e)
      result.failed.append(f"{app}: {e}")

  return result


def _mirror_repos(ctx: KelsoCtx, result: RecoverResult) -> None:
  for repo in ctx.config.repos.values():
    if not repo.mirrored:
      continue
    try:
      repo_lib.mirror(repo, ctx)
      result.mirrored.append(repo.name)
    except Exception as e:
      logger.warning("could not fetch repo %s: %s", repo.name, e)
      result.unmirrored.append(f"{repo.name}: {e}")
