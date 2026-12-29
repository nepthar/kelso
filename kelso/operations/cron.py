import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from filelock import FileLock, Timeout

from kelso.lib.activity import Activity
from kelso.lib.apps import AppID
from kelso.lib.cron import CronRun, cron_runs
from kelso.lib.kelso import KelsoCtx, write_lock_holder
from kelso.operations._common import logger
from kelso.operations.run import run_command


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


def set_cron_enabled(ctx: KelsoCtx, app: AppID, name: str, enabled: bool) -> None:
  with ctx.app_lock(app, f"cron {app} {name}"):
    jobs = ctx.require_loaded_spec(app).manifest.cron
    if name not in jobs:
      have = ", ".join(jobs) or "none"
      raise ValueError(f"{app} has no cron job {name!r}; its cron jobs: {have}")
    ctx.app_store(app).set_cron_disabled(name, not enabled)
    logger.info("%s cron job %s of %s", "Enabled" if enabled else "Disabled", name, app)


def _run(run: CronRun, ctx: KelsoCtx, echo: TextIO | None, started_by: str) -> None:
  by = f"cron {run.app_id} {run.name}"
  with ctx.app_lock(run.app_id, by):
    # Recorded before it runs, so a job that crashes waits for its next time
    # rather than running again every tick.
    with ctx.kelso_lock(by):
      ctx.activity_log.write(f"apps/{run.app_id}/cron/{run.name}", _stamp())
    args = {"job": run.name, "command": run.command}
    with Activity(
      ctx, "cron", app=run.app_id, args=args, echo=echo, started_by=started_by
    ):
      code = run_command(run.app_id, run.command, shlex.split(run.args), ctx)
      if code != 0:
        raise RuntimeError(f"{run.command!r} exited with status {code}")


def _stamp() -> str:
  return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
