import shlex
import shutil
from collections.abc import Set
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from typing import Any

from kelso.lib.apps import AppID, record_app_status
from kelso.lib.backup import (
  APP_ROOT,
  BULK,
  DATA,
  PRE_RESTORE,
  Backup,
  backups,
  volume_dirs,
)
from kelso.lib.crypto import FernetCryptoEngine
from kelso.lib.kelso import KelsoCtx
from kelso.lib.recovery import master_key_at
from kelso.lib.restic import Restic, ResticError
from kelso.lib.rootfs import run_as_root
from kelso.lib.run_layout import AppRunData
from kelso.lib.spec import AppSpec
from kelso.lib.store import ROUTES_UNPUBLISHED
from kelso.lib.views import manifest_diff_view
from kelso.operations.backup import backup_app
from kelso.operations.load import materialize

logger = getLogger("kelso.operations.restore")


@dataclass(frozen=True)
class RestorePlan:
  app_id: AppID
  backup: Backup
  run_path: Path
  config_path: Path
  # No pre-restore backup is taken when undoing the last restore, or every undo
  # would make another and chase its own tail.
  is_latest_pre_restore: bool = False


@dataclass(frozen=True)
class SafetyBackupPlan:
  status: str
  note: str
  extra_bulk: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RestorePreview:
  app_id: AppID
  backup: Backup
  running_count: int
  current_state: str
  current_version: str | None
  target_version: str | None
  backup_loaded: bool
  backup_has_config: bool
  data_volumes: tuple[str, ...]
  bulk_volumes: tuple[str, ...]
  kept_data_volumes: tuple[str, ...]
  kept_bulk_volumes: tuple[str, ...]
  safety: SafetyBackupPlan
  is_latest_pre_restore: bool
  manifest_diff: dict[str, Any] | None
  manifest_diff_note: str | None
  mutable_images: tuple[str, ...] = ()
  backup_error: str | None = None

  def to_dict(self) -> dict[str, Any]:
    return {
      "app_id": str(self.app_id),
      "backup_id": self.backup.id,
      "taken_at": self.backup.time,
      "reason": self.backup.reason,
      "size": self.backup.size,
      "running_count": self.running_count,
      "current_state": self.current_state,
      "current_version": self.current_version,
      "target_version": self.target_version,
      "backup_loaded": self.backup_loaded,
      "backup_has_config": self.backup_has_config,
      "data_volumes": list(self.data_volumes),
      "bulk_volumes": list(self.bulk_volumes),
      "kept_data_volumes": list(self.kept_data_volumes),
      "kept_bulk_volumes": list(self.kept_bulk_volumes),
      "safety_backup": self.safety.status,
      "safety_backup_note": self.safety.note,
      "is_latest_pre_restore": self.is_latest_pre_restore,
      "manifest_diff": self.manifest_diff,
      "manifest_diff_note": self.manifest_diff_note,
      "mutable_images": list(self.mutable_images),
      "backup_error": self.backup_error,
    }


@dataclass(frozen=True)
class RestoreResult:
  app_id: AppID
  backup: Backup
  safety_backup_id: str | None
  loaded: bool
  run_data: AppRunData | None
  mutable_images: tuple[str, ...] = ()

  def summary(self) -> str:
    version = f" (v{self.backup.version})" if self.backup.version else ""
    lines = [
      f"Restored {self.app_id} from backup {self.backup.id}{version} ({self.backup.time})."
    ]
    if self.safety_backup_id:
      lines.append(f"Safety backup: {self.safety_backup_id}")
    if self.loaded:
      lines.append(f"App is stopped. Start it with `kelso start {self.app_id}`.")
    else:
      lines.append(
        f"This backup was taken while {self.app_id} was unloaded; its data and "
        f"config are restored, and it remains unloaded. Load it with "
        f"`kelso load {self.app_id}`."
      )
    if self.mutable_images:
      listed = ", ".join(self.mutable_images)
      verb = "is" if len(self.mutable_images) == 1 else "are"
      lines.append(
        f"Note: {listed} {verb} not digest-pinned, so starting may run a "
        f"different image build than when this backup was taken."
      )
    if self.safety_backup_id:
      lines.append(
        f"To undo this restore: `kelso restore {self.app_id} {self.safety_backup_id}`"
      )
    return "\n".join(lines)


def resolve_backup_app(raw: str, ctx: KelsoCtx, restic: Restic | None = None) -> AppID:
  try:
    return ctx.resolve_app_id(raw, prefer_loaded=True)
  except ValueError as err:
    if "Multiple apps matching" in str(err):
      raise
  backed = (
    {b.app for b in backups(restic) if b.app is not None}
    if restic is not None and restic.exists()
    else set()
  )
  found = [i for i in backed if i == raw] or sorted(i for i in backed if i.stem == raw)
  if len(found) == 1:
    return found[0]
  if len(found) > 1:
    listed = ", ".join(str(i) for i in found)
    raise ValueError(
      f'Multiple backed-up apps matching "{raw}" found: {listed}. '
      "Name the one you mean in full."
    )
  return AppID(raw)


def _find_in(app: AppID, backup_id: str, available: list[Backup]) -> Backup:
  for backup in available:
    if backup.id == backup_id:
      return backup
  detail = "\n".join(f"  {b.id}  {b.reason}" for b in reversed(available))
  raise ValueError(
    f"No backup {backup_id} of {app}. Available:\n{detail or '  (none)'}"
  )


def find_backup(app: AppID, backup_id: str, restic: Restic) -> Backup:
  return _find_in(app, backup_id, backups(restic, app))


def latest_pre_restore_id(available: list[Backup]) -> str | None:
  pre_restores = [b for b in available if b.reason == PRE_RESTORE]
  return pre_restores[-1].id if pre_restores else None


def _require_stopped(app: AppID, ctx: KelsoCtx) -> None:
  running_count = ctx.run_state(app).running_count
  if running_count:
    raise ValueError(
      f"App {app} has {running_count} running Kelso-labeled container(s); "
      f"run `kelso stop {app}` first"
    )


def _mutable_images(spec: AppSpec) -> tuple[str, ...]:
  return tuple(
    dict.fromkeys(
      unit.image for unit in spec.run_units.values() if "@sha256:" not in unit.image
    )
  )


def _volume_dir_names(path: Path) -> tuple[str, ...]:
  if not path.is_dir():
    return ()
  return tuple(sorted(entry.name for entry in path.iterdir() if entry.is_dir()))


def _safety_backup_plan(
  app: AppID,
  run_path: Path,
  config_path: Path,
  replaced_data: Set[str],
  replaced_bulk: Set[str],
  *,
  is_latest_pre_restore: bool,
  backup_first: bool,
  ctx: KelsoCtx,
) -> SafetyBackupPlan:
  has_run = run_path.exists()
  has_config = config_path.is_file()
  live_data = frozenset(volume_dirs(ctx, app, DATA))
  live_bulk = frozenset(volume_dirs(ctx, app, BULK))
  overwritten_data = live_data & replaced_data
  overwritten_bulk = live_bulk & replaced_bulk
  has_state = has_run or has_config or bool(overwritten_data) or bool(overwritten_bulk)
  if not has_state:
    return SafetyBackupPlan("none", "not needed (no existing state)")
  if not backup_first:
    return SafetyBackupPlan(
      "skipped", "skipped (--no-backup); current state will be overwritten"
    )
  if is_latest_pre_restore:
    return SafetyBackupPlan(
      "skipped", f"skipped (already the newest {PRE_RESTORE} backup)"
    )
  if ctx.dev_source(app) is not None:
    return SafetyBackupPlan(
      "skipped",
      "skipped (development app; current data replaced without a backup)",
    )
  if not has_config:
    parts = []
    if has_run:
      parts.append("loaded copy")
    if overwritten_data:
      parts.append(f"data ({', '.join(sorted(overwritten_data))})")
    if overwritten_bulk:
      parts.append(f"bulk ({', '.join(sorted(overwritten_bulk))})")
    what = ", ".join(parts)
    return SafetyBackupPlan(
      "blocked",
      f"cannot take a restorable safety backup because {config_path} is missing; "
      f"existing {what} would be overwritten without an undo point. Copy it "
      f"elsewhere or pass --no-backup to overwrite it.",
    )
  store = ctx.existing_app_store(app)
  selected_bulk = store.backed_up_bulk() if store is not None else frozenset()
  added_bulk = sorted(overwritten_bulk - selected_bulk)
  note = "taken before restore"
  if added_bulk:
    note += f" (also includes bulk: {', '.join(added_bulk)})"
  return SafetyBackupPlan("taken", note, frozenset(overwritten_bulk))


def restore_plan(
  app: AppID, backup_id: str, ctx: KelsoCtx, restic: Restic
) -> RestorePlan:
  available = backups(restic, app)
  backup = _find_in(app, backup_id, available)
  _require_stopped(app, ctx)
  return RestorePlan(
    app_id=app,
    backup=backup,
    run_path=ctx.loaded_paths(app).run_path,
    config_path=ctx.config.app_config_path(app),
    is_latest_pre_restore=latest_pre_restore_id(available) == backup.id,
  )


def restore_preview(
  app: AppID,
  backup_id: str,
  ctx: KelsoCtx,
  restic: Restic,
  *,
  backup_first: bool = True,
) -> RestorePreview:
  available = backups(restic, app)
  backup = _find_in(app, backup_id, available)
  is_latest_pre = latest_pre_restore_id(available) == backup.id
  running_count = ctx.run_state(app).running_count
  data_volumes = backup.volumes(DATA)
  bulk_volumes = backup.volumes(BULK)
  live_data = set(volume_dirs(ctx, app, DATA))
  live_bulk = set(volume_dirs(ctx, app, BULK))
  kept_data = tuple(sorted(live_data - set(data_volumes)))
  kept_bulk = tuple(sorted(live_bulk - set(bulk_volumes)))
  safety = _safety_backup_plan(
    app,
    ctx.loaded_paths(app).run_path,
    ctx.config.app_config_path(app),
    frozenset(data_volumes),
    frozenset(bulk_volumes),
    is_latest_pre_restore=is_latest_pre,
    backup_first=backup_first,
    ctx=ctx,
  )

  current_spec: AppSpec | None = None
  current_broken = False
  try:
    current_spec = ctx.loaded_spec(app)
  except ValueError:
    current_broken = True
  if current_spec is not None:
    current_version: str | None = current_spec.version
  else:
    store = ctx.existing_app_store(app)
    current_version = (
      (str(store.get_meta("loaded_version") or "") or None) if store else None
    )

  backup_spec: AppSpec | None = None
  backup_error: str | None = None
  if not backup.has_config:
    backup_error = f"Backup {backup.id} holds no config.logtab and cannot be restored."
  if backup.has_bundle and DATA in backup.snapshots:
    manifest_path = f"{APP_ROOT}/{app}/app_bundle/manifest.toml"
    try:
      raw = restic.dump(
        backup.snapshots[DATA], manifest_path, what=f"read {app}'s saved manifest"
      )
      backup_spec = AppSpec.from_bytes(
        raw.encode(), app, Path(f"backup:{backup.id}/app_bundle/manifest.toml")
      )
    except (ResticError, ValueError) as e:
      backup_error = f"Saved manifest in backup {backup.id} could not be read: {e}"

  target_version = (
    backup_spec.version if backup_spec is not None else (backup.version or None)
  )
  mutable_images = _mutable_images(backup_spec) if backup_spec is not None else ()

  if not backup.has_bundle:
    manifest_diff = None
    manifest_diff_note = "Backup was taken while unloaded (no saved manifest)."
  elif backup_spec is None:
    manifest_diff = None
    manifest_diff_note = backup_error or "Saved manifest is unavailable."
  elif current_broken:
    manifest_diff = None
    manifest_diff_note = (
      "Current loaded manifest is unreadable; restore will replace it."
    )
  elif current_spec is None:
    manifest_diff = None
    manifest_diff_note = "App is not currently loaded; manifest comparison unavailable."
  else:
    manifest_diff = manifest_diff_view(current_spec, backup_spec)
    manifest_diff_note = None

  return RestorePreview(
    app_id=app,
    backup=backup,
    running_count=running_count,
    current_state=ctx.app_state(app),
    current_version=current_version,
    target_version=target_version,
    backup_loaded=backup.has_bundle,
    backup_has_config=backup.has_config,
    data_volumes=data_volumes,
    bulk_volumes=bulk_volumes,
    kept_data_volumes=kept_data,
    kept_bulk_volumes=kept_bulk,
    safety=safety,
    is_latest_pre_restore=is_latest_pre,
    manifest_diff=manifest_diff,
    manifest_diff_note=manifest_diff_note,
    mutable_images=mutable_images,
    backup_error=backup_error,
  )


def _remove_as_root(path: Path) -> None:
  if path.exists():
    run_as_root(
      f"remove {path}", f"rm -rf -- {shlex.quote(str(path.resolve()))}", [path.parent]
    )


def _replace_volumes(app: AppID, kind: str, restored: Path, ctx: KelsoCtx) -> None:
  if not restored.is_dir():
    return
  names = _volume_dir_names(restored)
  if not names:
    return
  live_root = ctx.config.volume_roots[kind] / app
  live_root.mkdir(parents=True, exist_ok=True)

  # Containers write as root, so do it in one container: failing to start it
  # fails before anything is deleted. Use the resolved root to match the bind
  # mount, and so a target that is a symlink is replaced, not followed.
  root = live_root.resolve()
  targets = " ".join(shlex.quote(str(root / name)) for name in names)
  sources = " ".join(shlex.quote(str(restored.resolve() / name)) for name in names)
  script = f"set -e; rm -rf -- {targets}; cp -a -- {sources} {shlex.quote(str(root))}"
  run_as_root(f"restore the {kind} volumes of {app}", script, [live_root, restored])


def _undo_hint(app: AppID, safety_id: str | None) -> str:
  if not safety_id:
    return ""
  return f" To undo the restore, run `kelso restore {app} {safety_id}`."


def restore(
  plan: RestorePlan, ctx: KelsoCtx, restic: Restic, *, backup_first: bool = True
) -> RestoreResult:
  app = plan.app_id
  # Not the kelso lock: restic reads and the backup below run without it.
  with ctx.app_lock(app, f"restore {app}"):
    _require_stopped(app, ctx)
    backup = plan.backup
    scratch = ctx.config.temp_root / "restore" / str(app)
    _remove_as_root(scratch)
    try:
      for part in (DATA, BULK):
        if part in backup.snapshots:
          restic.restore(backup.snapshots[part], scratch, what=f"read {app}'s backup")
      tree = scratch / APP_ROOT.lstrip("/") / str(app)
      return _restore_from(plan, tree, ctx, restic, backup_first=backup_first)
    finally:
      _remove_as_root(scratch)


def _restore_from(
  plan: RestorePlan, tree: Path, ctx: KelsoCtx, restic: Restic, *, backup_first: bool
) -> RestoreResult:
  app = plan.app_id
  if not (tree / "config.logtab").is_file():
    raise ValueError(
      f"Backup {plan.backup.id} of {app} holds no config; nothing was changed"
    )

  # Parse the backup's loaded copy before touching anything; a broken one fails
  # here with the current state intact.
  bundle = tree / "app_bundle"
  try:
    spec = AppSpec.from_file(bundle / "manifest.toml", app) if bundle.is_dir() else None
  except ValueError as e:
    raise ValueError(
      f"Backup {plan.backup.id} of {app} has an invalid manifest; "
      f"nothing was changed.\n{e}"
    ) from e

  replaced_data = frozenset(_volume_dir_names(tree / DATA))
  replaced_bulk = frozenset(_volume_dir_names(tree / BULK))
  safety = _safety_backup_plan(
    app,
    plan.run_path,
    plan.config_path,
    replaced_data,
    replaced_bulk,
    is_latest_pre_restore=plan.is_latest_pre_restore,
    backup_first=backup_first,
    ctx=ctx,
  )
  if safety.status == "blocked":
    raise ValueError(f"Cannot restore {app}; nothing was changed. {safety.note}")

  pre: str | None = None
  if safety.status == "taken":
    try:
      pre = backup_app(
        app, ctx, restic, reason=PRE_RESTORE, extra_bulk=safety.extra_bulk
      )
    except Exception as e:
      raise ValueError(
        f"Backing up {app} before restoring failed; nothing was changed. "
        f"Fix the problem below, or pass --no-backup to skip.\n{e}"
      ) from e
    if pre:
      logger.info("backed up %s before restoring, as %s", app, pre)
  elif safety.status == "skipped" and backup_first and not plan.is_latest_pre_restore:
    # Emit the standard development-mode skip note when applicable.
    if ctx.dev_source(app) is not None:
      from kelso.lib.backup import skip_dev

      skip_dev(ctx, app, PRE_RESTORE)

  with ctx.kelso_lock(f"restore {app}"):
    try:
      _replace_volumes(app, DATA, tree / DATA, ctx)
    except Exception as e:
      raise ValueError(
        f"Replacing data volumes of {app} from backup {plan.backup.id} failed; "
        f"live data may be partially replaced (volume replacement deletes before "
        f"copying).{_undo_hint(app, pre)}\n{e}"
      ) from e
    try:
      _replace_volumes(app, BULK, tree / BULK, ctx)
    except Exception as e:
      raise ValueError(
        f"Replacing bulk volumes of {app} from backup {plan.backup.id} failed "
        f"after data volumes were already replaced; live state is partially "
        f"replaced.{_undo_hint(app, pre)}\n{e}"
      ) from e

    plan.config_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(tree / "config.logtab", plan.config_path)
    ctx.app_store(app).clear_flags(ROUTES_UNPUBLISHED)
    # Taken before a rekey, its secrets are under the key current then: append
    # them again under today's.
    then = master_key_at(ctx.config.master_keyfile, plan.backup.time)
    if then and then != ctx.config.master_key:
      ctx.app_store(app).rekey_secrets(FernetCryptoEngine(then))

    if plan.run_path.exists():
      shutil.rmtree(plan.run_path)
    if spec is None:
      record_app_status("restored", app, ctx, backup=plan.backup.id)
      logger.info(
        "restored %s from backup %s; it was not loaded then", app, plan.backup.id
      )
      return RestoreResult(
        app_id=app,
        backup=plan.backup,
        safety_backup_id=pre,
        loaded=False,
        run_data=None,
      )

    plan.run_path.mkdir(parents=True, mode=0o700)
    shutil.copytree(bundle, plan.run_path / "app_bundle")
    try:
      run_data = materialize(spec, ctx)
    except Exception as e:
      record_app_status("restore-failed", app, ctx)
      raise ValueError(
        f"App {app}'s data, config and bundle were restored from backup "
        f"{plan.backup.id}, but rebuilding compose.yml and routes failed; "
        f"fix the problem below and run `kelso load {app}`.{_undo_hint(app, pre)}\n{e}"
      ) from e

    record_app_status("restored", app, ctx, backup=plan.backup.id)
    logger.info("restored %s from backup %s", app, plan.backup.id)
    return RestoreResult(
      app_id=app,
      backup=plan.backup,
      safety_backup_id=pre,
      loaded=True,
      run_data=run_data,
      mutable_images=_mutable_images(spec),
    )
