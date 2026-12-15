import shlex
from dataclasses import dataclass
from pathlib import Path

from kelso.lib.apps import AppID, record_app_action
from kelso.lib.backup import (
  UPDATE,
  backup_app,
  create_repository,
  forget_expired,
  refuse_same_second,
  repository,
  run_id,
)
from kelso.lib.bundle import load_bundle
from kelso.lib.configflow.app import app_config_request
from kelso.lib.docker import pull_image
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle._common import logger
from kelso.lib.lifecycle.load import LoadResult, load
from kelso.lib.lifecycle.run import start, stop
from kelso.lib.lifecycle.updown import DEFAULT_WAIT, ensure_ready
from kelso.lib.observations import NEWER_IMAGES
from kelso.lib.spec import AppSpec
from kelso.lib.store import FAILED, STOPPED_BY_OPERATOR


@dataclass(frozen=True)
class UpdateResult:
  previous: str | None
  load: LoadResult
  backup: str | None
  was_running: bool
  started: bool = False

  def summary(self) -> str:
    app = self.load.spec.app
    version = self.load.spec.version
    if self.previous == version:
      first = (
        f"Reloaded {app} at {version}: its source changed without a new version number"
      )
    else:
      first = (
        f"Updated {app} from {self.previous or 'an unrecorded version'} to {version}"
      )
    lines = [first]
    if self.backup:
      lines.append(f"  backup {self.backup} holds the version it replaced")
    if self.was_running:
      lines.append(f"Restarted {app}")
    elif self.started:
      lines.append(f"Started {app}")
    lines.extend(volume.warning() for volume in self.load.dropped_volumes)
    return "\n".join(lines)


def update_source(app: AppID, ctx: KelsoCtx) -> Path:
  if not ctx.is_loaded(app):
    raise ValueError(f"App {app} is not loaded; run `kelso load {app}` first")
  origin = ctx.loaded_origin(app)
  if origin is None or not origin.exists():
    raise ValueError(
      f"App {app} was loaded from {origin or 'a source kelso did not record'}, "
      f"which is gone. Load it again from where it lives now with `kelso load`."
    )
  return origin


def update_spec(app: AppID, ctx: KelsoCtx) -> AppSpec:
  source = update_source(app, ctx)
  try:
    return load_bundle(source).app_spec()
  except ValueError as e:
    raise ValueError(f"Nothing changed: {app}'s source does not parse. {e}") from e


def _check_settings(spec: AppSpec, source: Path, ctx: KelsoCtx) -> None:
  missing = app_config_request(spec, ctx).missing()
  if missing:
    raise ValueError(
      f"Nothing changed. The update to {spec.app} needs {', '.join(missing)}. "
      f"Run `kelso config {shlex.quote(str(source))} --edit`, then try again."
    )


def update(
  app: AppID,
  ctx: KelsoCtx,
  *,
  backup: bool = True,
  start_after: bool = False,
  wait: float = DEFAULT_WAIT,
) -> UpdateResult:
  source = update_source(app, ctx)
  spec = update_spec(app, ctx)
  if start_after or ctx.run_state(app).running_count:
    _check_settings(spec, source, ctx)

  for image in sorted({unit.image for unit in spec.run_units.values()}):
    logger.info("Pulling %s", image)
    pull_image(image)

  by = f"update {app}"
  previous = ctx.app_store(app).get_meta("loaded_version")
  with ctx.app_lock(app, by):
    with ctx.kelso_lock(by):
      running = bool(ctx.run_state(app).running_count)
      if running or start_after:
        _check_settings(spec, source, ctx)
      if running:
        stop(app, ctx)
    name = None
    if backup:
      try:
        restic = repository(ctx)
        create_repository(ctx, restic)
        run = run_id()
        refuse_same_second(restic, run, app)
        name = backup_app(app, ctx, restic, reason=UPDATE, run=run).id
        forget_expired(ctx, restic, prune=False)
      except Exception as e:
        if running:
          with ctx.kelso_lock(by):
            start(app, ctx)
        raise ValueError(
          f"Nothing changed: backing up {app} before updating failed. Fix the "
          f"problem below, or pass --no-backup to update without one.\n{e}"
        ) from e

    should_start = running or start_after
    with ctx.kelso_lock(by):
      try:
        loaded = load(app, source, ctx, version_change=True)
      except Exception as e:
        # Not the operator's stop, but `kelso up` and boot must leave it the same.
        store = ctx.app_store(app)
        store.set_meta(STOPPED_BY_OPERATOR, True)
        store.set_meta(FAILED, True)
        back = (
          f"run `kelso restore {app} {name}`." if name else "load the old bundle again."
        )
        raise RuntimeError(
          f"{e}\n{app} is stopped. To go back to "
          f"{previous or 'the old version'}, {back}"
        ) from e
      record_app_action(
        "updated",
        app,
        ctx,
        version=spec.version,
        previous=previous or "",
        backup=name or "",
      )
      store = ctx.app_store(app)
      if store.get_meta(NEWER_IMAGES):
        store.set_meta(NEWER_IMAGES, None)
      if should_start:
        start(app, ctx)
    if should_start:
      ensure_ready(app, wait=wait, backup=name)
  return UpdateResult(previous, loaded, name, running, should_start)
