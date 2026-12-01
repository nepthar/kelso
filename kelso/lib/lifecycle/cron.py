import shlex
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from filelock import FileLock, Timeout

from kelso.lib.activity import Activity
from kelso.lib.apps import AppID
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.kelso import KelsoCtx, write_lock_holder
from kelso.lib.lifecycle._common import logger
from kelso.lib.lifecycle.run import run_command

SCHEDULED = "scheduled"
SKIP = "skip"
DISABLED = "disabled"


@dataclass(frozen=True)
class CronRun:
  app_id: AppID
  name: str
  command: str
  args: str
  schedule: str
  # Aware, in the host's local zone.
  next_at: datetime
  # Whether the unit its command runs in is up; a tick skips it otherwise.
  runnable: bool
  enabled: bool = True

  @property
  def status(self) -> str:
    if not self.enabled:
      return DISABLED
    return SCHEDULED if self.runnable else SKIP


def cron_runs(ctx: KelsoCtx) -> list[CronRun]:
  last_ran = {
    key.removeprefix("apps/"): entry.value
    for key, entry in ctx.activity_log.scan("apps/").items()
    if "/cron/" in key
  }
  now = datetime.now(UTC)
  runs = []
  for observation in ctx.observations():
    try:
      spec = ctx.loaded_spec(observation.app_id) if observation.loaded else None
    except ValueError as e:
      logger.error("cron jobs for %s skipped: %s", observation.app_id, e)
      continue
    if spec is None or not spec.manifest.cron:
      continue
    app = observation.app_id
    up = {c.run_unit for c in observation.containers if c.state.lower() == "running"}
    loaded_at = ctx.app_store(app).get_meta("loaded_at")
    for name, entry in spec.manifest.cron.items():
      since = last_ran.get(f"{app}/cron/{name}") or loaded_at
      start = _instant(since) if since else now
      enabled, toggled = ctx.kelso_db.scheduled(f"{app}/{name}")
      # Re-enabled, it waits for its next time rather than catching up.
      if toggled is not None:
        start = max(start, _instant(toggled))
      runs.append(
        CronRun(
          app_id=app,
          name=name,
          command=entry.command,
          args=entry.args,
          schedule=entry.schedule,
          next_at=_next(entry.schedule, start),
          runnable=spec.commands[entry.command].run_unit in up,
          enabled=enabled,
        )
      )
  return sorted(runs, key=lambda run: (run.next_at, run.app_id, run.name))


def tick(
  ctx: KelsoCtx, *, by: str, started_by: str, echo: TextIO | None = None
) -> list[CronRun] | None:
  path = cron_lock_path(ctx)
  lock = FileLock(path)
  try:
    lock.acquire(timeout=0)
  except Timeout:
    return None
  try:
    write_lock_holder(path, by)
    now = datetime.now(UTC)
    ran = []
    for run in cron_runs(ctx):
      if run.next_at > now or not run.runnable or not run.enabled:
        continue
      try:
        _run(run, ctx, echo, started_by)
      except Exception as e:  # noqa: BLE001 - one failed job must not end the tick
        logger.warning("cron %s of %s failed: %s", run.name, run.app_id, e)
      ran.append(run)
    return ran
  finally:
    lock.release()


def cron_lock_path(ctx: KelsoCtx) -> Path:
  return ctx.config.lock_root / "cron.lock"


def find_cron(ctx: KelsoCtx, app: AppID, name: str) -> CronRun:
  runs = [run for run in cron_runs(ctx) if run.app_id == app]
  for run in runs:
    if run.name == name:
      return run
  if not runs:
    raise ValueError(f"{app} has no cron jobs, or is not loaded")
  names = ", ".join(run.name for run in runs)
  raise ValueError(f"{app} has no cron job {name!r}; it has: {names}")


def set_cron_enabled(ctx: KelsoCtx, app: AppID, name: str, enabled: bool) -> None:
  """Caller holds the kelso lock."""
  find_cron(ctx, app, name)
  ctx.kelso_db.set_scheduled(f"{app}/{name}", enabled=enabled, at=_stamp())
  logger.info("%s cron job %s of %s", "Enabled" if enabled else "Disabled", name, app)


def run_cron(run: CronRun, ctx: KelsoCtx) -> None:
  """Run it now, recorded as its last run; raises if the command fails."""
  by = f"cron {run.app_id} {run.name}"
  with ctx.app_lock(run.app_id, by):
    # Recorded before it runs, so a job that crashes waits for its next time
    # rather than running again every tick.
    with ctx.kelso_lock(by):
      ctx.activity_log.write(f"apps/{run.app_id}/cron/{run.name}", _stamp())
    code = run_command(run.app_id, run.command, shlex.split(run.args), ctx)
    if code != 0:
      raise RuntimeError(f"{run.command!r} exited with status {code}")


def _run(run: CronRun, ctx: KelsoCtx, echo: TextIO | None, started_by: str) -> None:
  args = {"job": run.name, "command": run.command}
  with Activity(
    ctx, "cron", app=run.app_id, args=args, echo=echo, started_by=started_by
  ):
    run_cron(run, ctx)


def _stamp() -> str:
  return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _instant(text: str) -> datetime:
  return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _next(schedule: str, since: datetime) -> datetime:
  local = since.astimezone().replace(tzinfo=None)
  return CronSchedule.parse(schedule).next_after(local).astimezone()
