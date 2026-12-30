from collections.abc import Callable, Iterable, Set

from kelso.lib import backup
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.restic import Restic
from kelso.operations.run import start, stop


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
  extra_bulk: Set[str] = frozenset(),
) -> str | None:
  by = f"back up {app}"
  with ctx.app_lock(app, by):
    if backup.skip_dev(ctx, app, reason):
      return None
    if restic is None:
      restic = backup.repository(ctx)
      backup.create_repository(ctx, restic)
    if run is None:
      run = backup.run_id()
      backup.refuse_same_second(restic, run, app)
    tags = {
      "kelso_id": ctx.kelso_id(),
      "app": str(app),
      "version": _version(ctx, app),
      "reason": reason,
      "run": run,
    }
    bulk = backup.bulk_sources(ctx, app, extra=extra_bulk)
    bulk_names = [guest.rsplit("/", 1)[-1] for guest in bulk.values()]
    backup.refuse_without_space(
      restic,
      {**backup.app_sources(ctx, app), **bulk},
      by,
      estimated_bytes=backup.recorded_app_bytes(ctx, app, bulk_names),
    )
    running = False
    if ctx.is_loaded(app):
      with ctx.kelso_lock(by):
        running = bool(ctx.run_state(app).running_count)
        if running:
          stop(app, ctx)
    try:
      restic.backup(
        backup.app_sources(ctx, app),
        {**tags, "part": backup.DATA},
        what=f"back up {app}",
      )
    finally:
      if running:
        with ctx.kelso_lock(by):
          start(app, ctx)

    # Written once and read while the app runs: nothing is gained by stopping.
    if bulk:
      restic.backup(
        bulk, {**tags, "part": backup.BULK}, what=f"back up {app}'s bulk volumes"
      )
    if reason == backup.UPDATE:
      backup.forget_expired(ctx, restic, prune=False)
    return run


def backup_state(ctx: KelsoCtx, restic: Restic, *, reason: str, run: str) -> str:
  tags = {
    "kelso_id": ctx.kelso_id(),
    backup.STATE: "kelso",
    "reason": reason,
    "run": run,
  }
  scratch = ctx.config.temp_root / "backup-state"
  scratch.mkdir(parents=True, exist_ok=True)
  links = scratch / "links.toml"
  with ctx.kelso_lock("back up kelso's state"):
    links.write_text(backup.links_toml(ctx))
    try:
      sources = {**backup.state_sources(ctx), links: backup.LINKS_FILE}
      return restic.backup(
        sources,
        tags,
        what="back up kelso's own state",
        exclude=backup.state_exclusions(ctx),
      )
    finally:
      links.unlink(missing_ok=True)


def run_backups(
  ctx: KelsoCtx, *, reason: str, apps: Iterable[AppID] | None = None
) -> backup.RunResult | None:
  if reason == backup.SCHEDULED and ctx.config.dev_mode:
    backup.logger.info("Scheduled backups are paused by dev_mode.")
    return None
  if apps is not None:
    # Avoid creating a repository for a request that will do nothing.
    apps = [app for app in apps if not backup.skip_dev(ctx, app, reason)]
    if not apps:
      return None
  result = backup.RunResult(run=backup.run_id())
  everything = apps is None

  def record(*, finished: bool) -> None:
    run = {
      "run": result.run,
      "time": backup.stamp(backup.now()),
      "reason": reason,
      "everything": everything,
      "finished": finished,
      "backed_up": result.backed_up,
      "failed": result.failed,
    }
    ctx.kelso_db.record_backup_run(run, succeeded=backup.succeeded(run))

  def could_not_start(e: Exception) -> None:
    result.failed.append(str(e))
    record(finished=True)

  try:
    restic = backup.repository(ctx)
  except Exception as e:
    could_not_start(e)
    raise
  backup.refuse_same_second(restic, result.run)
  try:
    result.created = backup.create_repository(ctx, restic)
  except Exception as e:
    could_not_start(e)
    raise
  record(finished=False)
  for app in backup.backed_up_apps(ctx) if apps is None else apps:
    try:
      if backup_app(app, ctx, restic, reason=reason, run=result.run):
        result.backed_up.append(str(app))
    except Exception as e:
      backup.logger.error("could not back up %s: %s", app, e)
      result.failed.append(f"{app}: {e}")

  if everything:
    # Recorded again before kelsodb is backed up, so a kelso restored from
    # this run says this run was its last; the restore marks it finished.
    record(finished=False)
    try:
      backup_state(ctx, restic, reason=reason, run=result.run)
      result.state_backed_up = True
    except Exception as e:
      backup.logger.error("could not back up kelso's state: %s", e)
      result.failed.append(f"kelso's state: {e}")
  for what, step in (
    ("forget expired backups", lambda: backup.forget_expired(ctx, restic)),
    ("repository check", restic.check),
  ):
    try:
      step()
    except Exception as e:
      backup.logger.error("%s failed: %s", what, e)
      result.failed.append(f"{what}: {e}")
  record(finished=True)
  return result


def report_backup(
  result: backup.RunResult | None,
  *,
  emit: Callable[[str], None] = backup.logger.info,
  first_backup: str = (
    "This is the first backup. Only the recovery phrase can read it. "
    "Run `kelso secret recovery-phrase` to see it."
  ),
) -> None:
  if result is None:
    return
  for app in result.backed_up:
    emit(f"Backed up {app}")
  if result.state_backed_up:
    emit("Backed up kelso's own state")
  emit(f"Backup {result.run}")
  if result.created:
    emit(first_backup)
  if result.failed:
    raise ValueError(
      f"{len(result.failed)} could not be backed up:\n"
      + "\n".join(f"  {failure}" for failure in result.failed)
    )
