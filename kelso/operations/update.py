import shlex
from dataclasses import dataclass
from pathlib import Path

from kelso.lib.apps import AppID, record_app_status
from kelso.lib.backup import UPDATE
from kelso.lib.bundle import load_bundle
from kelso.lib.configflow.app import app_config_request
from kelso.lib.image_pins import (
  IMAGE_PINS_META,
  ImageChange,
  diff_image_pins,
  load_valid_pins,
  prepare_update_pins,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import NEWER_IMAGES
from kelso.lib.spec import AppSpec
from kelso.lib.store import FAILURE, STOPPED_BY_OPERATOR
from kelso.operations.backup import backup_app
from kelso.operations.load import load
from kelso.operations.run import capture_running_pins, start, stop
from kelso.operations.updown import DEFAULT_WAIT, ensure_ready, go_back


@dataclass(frozen=True)
class UpdateResult:
  previous: str | None
  version: str
  backup: str | None
  was_running: bool
  started: bool = False
  image_changes: tuple[ImageChange, ...] = ()

  def summary(self, app: AppID) -> str:
    if self.previous == self.version:
      if self.image_changes:
        first = f"Updated {app} at {self.version}: newer image build(s)"
      else:
        first = (
          f"Reloaded {app} at {self.version}: its source changed without a new "
          f"version number"
        )
    else:
      first = (
        f"Updated {app} from {self.previous or 'an unrecorded version'} to "
        f"{self.version}"
      )
    lines = [first]
    lines.extend(f"  {change.format()}" for change in self.image_changes)
    if self.backup:
      lines.append(f"  backup {self.backup} holds the version it replaced")
    if self.was_running:
      lines.append(f"Restarted {app}")
    elif self.started:
      lines.append(f"Started {app}")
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

  candidate_pins = prepare_update_pins(spec)

  by = f"update {app}"
  with ctx.app_lock(app, by):
    store = ctx.app_store(app)
    previous = store.get_meta("loaded_version")
    old_spec = ctx.readable_spec(app)
    old_pins = (
      load_valid_pins(store.get_meta(IMAGE_PINS_META), old_spec)
      if old_spec is not None
      else {}
    )
    with ctx.kelso_lock(by):
      running = bool(ctx.run_state(app).running_count)
      if running or start_after:
        _check_settings(spec, source, ctx)
      if running:
        capture_running_pins(app, ctx, allow_unverified=True)
        stop(app, ctx)
    old_pins = (
      load_valid_pins(store.get_meta(IMAGE_PINS_META), old_spec)
      if old_spec is not None
      else {}
    )
    name = None
    if backup:
      try:
        name = backup_app(app, ctx, reason=UPDATE)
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
        loaded = load(app, source, ctx, version_change=True, image_pins=candidate_pins)
      except Exception as e:
        # Not the operator's stop, but `kelso up` and boot must leave it the same.
        store = ctx.app_store(app)
        store.set_meta(STOPPED_BY_OPERATOR, True)
        store.set_meta(FAILURE, "update")
        back = (
          f"run `kelso restore {app} {name}`." if name else "load the old bundle again."
        )
        raise RuntimeError(
          f"{e}\n{app} is stopped. To go back to "
          f"{previous or 'the old version'}, {back}"
        ) from e
      new_pins = loaded.run_data.image_pins
      record_app_status(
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
        try:
          started = start(app, ctx)
          new_pins = started.run_data.image_pins
        except (ValueError, RuntimeError) as e:
          if name is None:
            raise
          raise RuntimeError(f"{e}\n{go_back(app, name)}") from e
    if should_start:
      ensure_ready(app, wait=wait, backup=name)
  return UpdateResult(
    previous,
    spec.version,
    name,
    running,
    should_start,
    image_changes=diff_image_pins(old_pins, new_pins),
  )
