import shlex
import shutil
from collections.abc import Set
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from typing import Any, Literal

from kelso.lib.apps import AppID, record_app_status
from kelso.lib.backup import (
  APP_ROOT,
  BULK,
  DATA,
  PRE_RESTORE,
  Backup,
  backups,
  find_backup_in,
  latest_pre_restores,
  loaded_version,
  skip_dev,
  volume_dirs,
)
from kelso.lib.crypto import FernetCryptoEngine
from kelso.lib.image_pins import (
  IMAGE_PINS_META,
  ImageChange,
  ImagePin,
  diff_image_pins,
  ensure_restored_pins,
  explicit_pin_for,
  load_valid_pins,
  parse_pins,
  read_pins_from_logtab,
  with_explicit_pins,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest_diff import format_change, manifest_diff_view
from kelso.lib.recovery import master_key_at
from kelso.lib.restic import Restic, ResticError
from kelso.lib.rootfs import run_as_root
from kelso.lib.spec import AppSpec
from kelso.lib.store import ROUTES_UNPUBLISHED
from kelso.operations.backup import backup_app
from kelso.operations.load import materialize

logger = getLogger("kelso.operations.restore")

SafetyStatus = Literal["taken", "none", "skipped", "dev", "blocked"]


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
  status: SafetyStatus
  note: str
  extra_bulk: frozenset[str] = frozenset()
  include_bundle: bool = True


def _volume_line(replaced: tuple[str, ...], kept: tuple[str, ...]) -> str:
  base = ", ".join(replaced) if replaced else "none in backup"
  return f"{base} (kept: {', '.join(kept)})" if kept else base


@dataclass(frozen=True)
class RestorePreview:
  app_id: AppID
  backup: Backup
  running_count: int
  current_version: str | None
  target_version: str | None
  data_volumes: tuple[str, ...]
  bulk_volumes: tuple[str, ...]
  kept_data_volumes: tuple[str, ...]
  kept_bulk_volumes: tuple[str, ...]
  safety: SafetyBackupPlan
  manifest_diff: dict[str, Any] | None
  manifest_diff_note: str | None
  mutable_images: tuple[str, ...] = ()
  image_changes: tuple[ImageChange, ...] = ()
  pinned_images: bool = False
  backup_errors: tuple[str, ...] = ()
  preview_warnings: tuple[str, ...] = ()

  @property
  def blockers(self) -> tuple[str, ...]:
    found: list[str] = []
    if self.running_count:
      found.append(f"Stop {self.app_id} before restoring (`kelso stop {self.app_id}`).")
    if self.safety.status == "blocked":
      found.append(self.safety.note)
    found.extend(self.backup_errors)
    return tuple(found)

  def _version_line(self) -> str:
    if not self.backup.has_bundle:
      return (
        f"{self.current_version} → unloaded" if self.current_version else "unloaded"
      )
    if self.current_version and self.target_version:
      if self.current_version != self.target_version:
        return f"{self.current_version} → {self.target_version}"
      return f"{self.target_version} (unchanged)"
    if self.target_version:
      return f"{self.target_version} (not currently loaded)"
    return "unknown"

  def format(self) -> str:
    reason = f", {self.backup.reason}" if self.backup.reason else ""
    rows = [
      ("Version", self._version_line()),
      (
        "State",
        "stopped"
        if self.running_count == 0
        else f"running ({self.running_count} container(s); stop first)",
      ),
      ("Data", _volume_line(self.data_volumes, self.kept_data_volumes)),
      ("Bulk", _volume_line(self.bulk_volumes, self.kept_bulk_volumes)),
      ("Host folders", "unchanged (temp and logs untouched)"),
      (
        "Configuration",
        "replaced (including secrets)"
        if self.backup.has_config
        else "missing in backup (cannot restore)",
      ),
      ("Safety backup", self.safety.note),
    ]
    if self.mutable_images:
      rows.append(
        (
          "Images",
          f"unpinned ({', '.join(self.mutable_images)}); "
          "may pull or run a different build than when backed up",
        )
      )
    elif self.pinned_images:
      rows.append(("Images", "pinned by digest"))
    lines = [
      f"Restore {self.app_id} from {self.backup.id} ({self.backup.time}{reason})",
      "",
      *(f"  {label:<16} {value}" for label, value in rows),
      "",
    ]
    if self.image_changes:
      lines.append("  Image digests")
      lines.extend(f"    {change.format()}" for change in self.image_changes)
      lines.append("")
    if self.manifest_diff is not None:
      if self.manifest_diff["changes"]:
        lines.append("  Manifest changes")
        lines.extend(
          f"    {format_change(row)}" for row in self.manifest_diff["changes"]
        )
      else:
        lines.append(
          "  Manifest changes  none (comments, formatting and table order are ignored)"
        )
    elif self.manifest_diff_note:
      lines.append(f"  Manifest changes  {self.manifest_diff_note}")
    for err in (*self.backup_errors, *self.preview_warnings):
      if err != self.manifest_diff_note:
        lines.append(f"  Warning           {err}")
    return "\n".join(lines)

  def to_dict(self) -> dict[str, Any]:
    return {
      "app_id": str(self.app_id),
      "backup_id": self.backup.id,
      "taken_at": self.backup.time,
      "reason": self.backup.reason,
      "running_count": self.running_count,
      "current_version": self.current_version,
      "target_version": self.target_version,
      "data_volumes": list(self.data_volumes),
      "bulk_volumes": list(self.bulk_volumes),
      "kept_data_volumes": list(self.kept_data_volumes),
      "kept_bulk_volumes": list(self.kept_bulk_volumes),
      "safety_backup": self.safety.status,
      "safety_backup_note": self.safety.note,
      "manifest_diff": self.manifest_diff,
      "manifest_diff_note": self.manifest_diff_note,
      "mutable_images": list(self.mutable_images),
      "image_changes": [
        {
          "unit": c.unit,
          "declared": c.declared,
          "before": c.before,
          "after": c.after,
        }
        for c in self.image_changes
      ],
      "blockers": list(self.blockers),
      "text": self.format(),
    }


@dataclass(frozen=True)
class RestoreResult:
  app_id: AppID
  backup: Backup
  safety_backup_id: str | None
  loaded: bool
  mutable_images: tuple[str, ...] = ()
  safety_backup_unloaded: bool = False

  def summary(self) -> str:
    version = f" (v{self.backup.version})" if self.backup.version else ""
    lines = [
      f"Restored {self.app_id} from backup {self.backup.id}{version} ({self.backup.time})."
    ]
    if self.safety_backup_id:
      extra = (
        " (data and config only; current manifest was unreadable)"
        if self.safety_backup_unloaded
        else ""
      )
      lines.append(f"Safety backup: {self.safety_backup_id}{extra}")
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
      if self.safety_backup_unloaded:
        lines.append(
          f"To undo this restore (data and config only; leaves {self.app_id} "
          f"unloaded): `kelso restore {self.app_id} {self.safety_backup_id}`"
        )
      else:
        lines.append(
          f"To undo this restore: `kelso restore {self.app_id} {self.safety_backup_id}`"
        )
    return "\n".join(lines)


def _require_stopped(app: AppID, ctx: KelsoCtx) -> None:
  running_count = ctx.run_state(app, check=True).running_count
  if running_count:
    raise ValueError(
      f"App {app} has {running_count} running Kelso-labeled container(s); "
      f"run `kelso stop {app}` first"
    )


def _mutable_images(
  spec: AppSpec, pins: dict[str, ImagePin] | None = None
) -> tuple[str, ...]:
  pinned = pins or {}
  return tuple(
    dict.fromkeys(
      unit.image
      for name, unit in spec.run_units.items()
      if name not in pinned and explicit_pin_for(unit.image) is None
    )
  )


def _volume_dir_names(path: Path) -> tuple[str, ...]:
  if not path.is_dir():
    return ()
  return tuple(sorted(entry.name for entry in path.iterdir() if entry.is_dir()))


def _safety_backup_plan(
  app: AppID,
  backup_id: str,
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
  overwritten_data = frozenset(volume_dirs(ctx, app, DATA)) & replaced_data
  overwritten_bulk = frozenset(volume_dirs(ctx, app, BULK)) & replaced_bulk
  if not (has_run or has_config or overwritten_data or overwritten_bulk):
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
      "dev",
      "skipped (development app; current data replaced without a backup)",
    )
  if not has_config:
    return SafetyBackupPlan(
      "blocked",
      f"cannot take a restorable safety backup because {config_path} is missing; "
      f"copy existing data elsewhere or run `kelso restore {app} {backup_id} "
      f"--no-backup` to overwrite it.",
    )
  include_bundle = True
  bundle_dir = ctx.loaded_paths(app).bundle_path_in_run
  if bundle_dir.is_dir():
    try:
      if ctx.loaded_spec(app) is None:
        include_bundle = False
    except ValueError:
      include_bundle = False
  store = ctx.existing_app_store(app)
  selected_bulk = store.backed_up_bulk() if store is not None else frozenset()
  added_bulk = sorted(overwritten_bulk - selected_bulk)
  details: list[str] = []
  if not include_bundle:
    details.append(
      "data and config only; current manifest is unreadable, so undo leaves the app unloaded"
    )
  if added_bulk:
    details.append(f"also includes bulk: {', '.join(added_bulk)}")
  note = "taken before restore"
  if details:
    note += f" ({'; '.join(details)})"
  return SafetyBackupPlan(
    "taken", note, overwritten_bulk, include_bundle=include_bundle
  )


def restore_plan(
  app: AppID,
  backup_id: str,
  ctx: KelsoCtx,
  restic: Restic,
  *,
  available: list[Backup] | None = None,
) -> RestorePlan:
  found = backups(restic, app) if available is None else available
  backup = find_backup_in(app, backup_id, found)
  _require_stopped(app, ctx)
  return RestorePlan(
    app_id=app,
    backup=backup,
    run_path=ctx.loaded_paths(app).run_path,
    config_path=ctx.config.app_config_path(app),
    is_latest_pre_restore=latest_pre_restores(found).get(app) == backup.id,
  )


def restore_preview(
  app: AppID,
  backup_id: str,
  ctx: KelsoCtx,
  restic: Restic,
  *,
  backup_first: bool = True,
  available: list[Backup] | None = None,
) -> RestorePreview:
  found = backups(restic, app) if available is None else available
  backup = find_backup_in(app, backup_id, found)
  is_latest_pre = latest_pre_restores(found).get(app) == backup.id
  running_count = ctx.run_state(app, check=True).running_count
  data_volumes = backup.volumes(DATA)
  bulk_volumes = backup.volumes(BULK)
  kept_data = tuple(sorted(set(volume_dirs(ctx, app, DATA)) - set(data_volumes)))
  kept_bulk = tuple(sorted(set(volume_dirs(ctx, app, BULK)) - set(bulk_volumes)))
  safety = _safety_backup_plan(
    app,
    backup.id,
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
  current_version = loaded_version(ctx, app) or None

  backup_spec: AppSpec | None = None
  backup_errors: list[str] = []
  preview_warnings: list[str] = []
  if not backup.has_config:
    backup_errors.append(
      f"Backup {backup.id} holds no config.logtab and cannot be restored."
    )
  if backup.has_bundle and DATA in backup.snapshots:
    manifest_path = f"{APP_ROOT}/{app}/app_bundle/manifest.toml"
    raw: str | None = None
    try:
      raw = restic.dump(
        backup.snapshots[DATA], manifest_path, what=f"read {app}'s saved manifest"
      )
    except ResticError as e:
      preview_warnings.append(
        f"Could not preview saved manifest in backup {backup.id}: {e}"
      )
    if raw is not None:
      try:
        backup_spec = AppSpec.from_bytes(
          raw.encode(), app, Path(f"backup:{backup.id}/app_bundle/manifest.toml")
        )
      except ValueError as e:
        backup_errors.append(f"Saved manifest in backup {backup.id} is invalid: {e}")

  target_version = (
    backup_spec.version if backup_spec is not None else (backup.version or None)
  )
  saved_pins: dict[str, ImagePin] | None = None
  if backup_spec is not None and backup.has_config and DATA in backup.snapshots:
    config_path = f"{APP_ROOT}/{app}/config.logtab"
    raw_config: str | None = None
    try:
      raw_config = restic.dump(
        backup.snapshots[DATA], config_path, what=f"read {app}'s saved image pins"
      )
    except ResticError as e:
      preview_warnings.append(
        f"Could not preview saved image pins in backup {backup.id}: {e}"
      )
    if raw_config is not None:
      try:
        saved_pins = with_explicit_pins(
          parse_pins(read_pins_from_logtab(raw_config), spec=backup_spec),
          backup_spec,
        )
      except ValueError as e:
        backup_errors.append(f"Saved image pins in backup {backup.id} are invalid: {e}")

  mutable_images = (
    _mutable_images(backup_spec, saved_pins)
    if backup_spec is not None and saved_pins is not None
    else ()
  )
  current_store = ctx.existing_app_store(app)
  current_pins = (
    load_valid_pins(current_store.get_meta(IMAGE_PINS_META), current_spec)
    if current_spec is not None and current_store is not None
    else {}
  )
  image_changes = (
    diff_image_pins(current_pins, saved_pins)
    if backup_spec is not None
    and saved_pins is not None
    and (current_pins or saved_pins)
    else ()
  )
  pinned_images = bool(
    backup_spec is not None
    and backup_spec.run_units
    and saved_pins is not None
    and not mutable_images
  )

  manifest_diff: dict[str, Any] | None = None
  manifest_diff_note: str | None = None
  if not backup.has_bundle:
    manifest_diff_note = "Backup was taken while unloaded (no saved manifest)."
  elif backup_spec is None:
    manifest_diff_note = (
      backup_errors[-1]
      if backup_errors
      else preview_warnings[-1]
      if preview_warnings
      else "Saved manifest is unavailable."
    )
  elif current_broken:
    manifest_diff_note = (
      "Current loaded manifest is unreadable; restore will replace it."
    )
  elif current_spec is None:
    manifest_diff_note = "App is not currently loaded; manifest comparison unavailable."
  else:
    manifest_diff = manifest_diff_view(current_spec, backup_spec)

  return RestorePreview(
    app_id=app,
    backup=backup,
    running_count=running_count,
    current_version=current_version,
    target_version=target_version,
    data_volumes=data_volumes,
    bulk_volumes=bulk_volumes,
    kept_data_volumes=kept_data,
    kept_bulk_volumes=kept_bulk,
    safety=safety,
    manifest_diff=manifest_diff,
    manifest_diff_note=manifest_diff_note,
    mutable_images=mutable_images,
    image_changes=image_changes,
    pinned_images=pinned_images,
    backup_errors=tuple(backup_errors),
    preview_warnings=tuple(preview_warnings),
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

  saved_pins: dict[str, ImagePin] = {}
  if spec is not None:
    try:
      saved_pins = with_explicit_pins(
        parse_pins(read_pins_from_logtab(tree / "config.logtab"), spec=spec), spec
      )
    except ValueError as e:
      raise ValueError(
        f"Backup {plan.backup.id} of {app} has invalid image pins; "
        f"nothing was changed.\n{e}"
      ) from e

  safety = _safety_backup_plan(
    app,
    plan.backup.id,
    plan.run_path,
    plan.config_path,
    frozenset(_volume_dir_names(tree / DATA)),
    frozenset(_volume_dir_names(tree / BULK)),
    is_latest_pre_restore=plan.is_latest_pre_restore,
    backup_first=backup_first,
    ctx=ctx,
  )
  if safety.status == "blocked":
    raise ValueError(f"Cannot restore {app}; nothing was changed. {safety.note}")

  if spec is not None:
    ensure_restored_pins(spec, saved_pins)

  pre: str | None = None
  safety_unloaded = False
  if safety.status == "taken":
    try:
      pre = backup_app(
        app,
        ctx,
        restic,
        reason=PRE_RESTORE,
        extra_bulk=safety.extra_bulk,
        include_bundle=safety.include_bundle,
      )
      safety_unloaded = bool(pre) and not safety.include_bundle
    except Exception as e:
      raise ValueError(
        f"Backing up {app} before restoring failed; nothing was changed. "
        f"Fix the problem below, or pass --no-backup to skip.\n{e}"
      ) from e
    if pre:
      logger.info("backed up %s before restoring, as %s", app, pre)
  elif safety.status == "dev":
    skip_dev(ctx, app, PRE_RESTORE)

  with ctx.kelso_lock(f"restore {app}"):
    for kind in (DATA, BULK):
      try:
        _replace_volumes(app, kind, tree / kind, ctx)
      except Exception as e:
        raise ValueError(
          f"Replacing {kind} volumes of {app} from backup {plan.backup.id} failed; "
          f"live state may be partially replaced.{_undo_hint(app, pre)}\n{e}"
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
        safety_backup_unloaded=safety_unloaded,
      )

    plan.run_path.mkdir(parents=True, mode=0o700)
    shutil.copytree(bundle, plan.run_path / "app_bundle")
    try:
      materialize(spec, ctx)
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
      mutable_images=_mutable_images(spec, saved_pins),
      safety_backup_unloaded=safety_unloaded,
    )
