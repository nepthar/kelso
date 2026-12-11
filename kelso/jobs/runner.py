import logging
import queue
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from kelso.jobs.backup import BackupJob, DeleteBackupJob, ScheduledBackupJob
from kelso.jobs.cleanup import CleanupJob
from kelso.jobs.cmd import CmdJob
from kelso.jobs.cron import CronTickJob
from kelso.jobs.image_check import ImageCheckJob
from kelso.jobs.job import DONE, FAILED, QUEUED, RUNNING, Job
from kelso.jobs.load import LoadJob
from kelso.jobs.metrics import HostMetricsJob, MetricsRollupJob, VolumeMetricsJob
from kelso.jobs.remove import RmJob, UnloadJob
from kelso.jobs.repo import RepoAddJob, RepoRemoveJob, RepoUpdateJob
from kelso.jobs.restart import RestartJob
from kelso.jobs.restore import RestoreJob
from kelso.jobs.start import StartJob
from kelso.jobs.stop import StopJob
from kelso.jobs.update import UpdateJob
from kelso.jobs.update_check import UpdateCheckJob
from kelso.jobs.updown import DownJob, UpJob
from kelso.lib.activity import BY_KELSOD
from kelso.lib.backup import next_backup_at
from kelso.lib.cronexpr import CronSchedule, describe
from kelso.lib.kelso import KelsoCtx

logger = logging.getLogger("kelso.jobs")

MAX_HISTORY = 200

# Every verb here takes the name of something that already exists -- an app id,
# a repo name, or a `command` the app's own manifest declares -- or, for
# `repo-add`, a github:// url. Nothing accepts a manifest or a filesystem path:
# those are the arguments that let a caller define what an app *is*, and
# defining an app means arbitrary bind mounts, which means root. Path-style
# `load`, and adding a local directory as a repo, stay CLI-only for exactly
# that reason; `job.app_target` is where the app-side refusal happens.
JOBS: dict[str, type[Job]] = {
  "start": StartJob,
  "stop": StopJob,
  "restart": RestartJob,
  "up": UpJob,
  "down": DownJob,
  "load": LoadJob,
  "update": UpdateJob,
  "backup": BackupJob,
  "scheduled-backup": ScheduledBackupJob,
  "restore": RestoreJob,
  "delete-backup": DeleteBackupJob,
  "cmd": CmdJob,
  "unload": UnloadJob,
  "rm": RmJob,
  "repo-add": RepoAddJob,
  "repo-update": RepoUpdateJob,
  "repo-remove": RepoRemoveJob,
  "volume-metrics": VolumeMetricsJob,
  "host-metrics": HostMetricsJob,
  "metrics-rollup": MetricsRollupJob,
  "cron-tick": CronTickJob,
  "image-check": ImageCheckJob,
  "update-check": UpdateCheckJob,
  "cleanup": CleanupJob,
}

# Kelso's own upkeep: verb -> its cron schedule. `scheduled-backup` is one
# too, on the [backup] schedule in config.toml, which is its only switch.
EVERY = {
  "host-metrics": "*/5 * * * *",
  "cron-tick": "*/5 * * * *",
  "volume-metrics": "0 * * * *",
  "metrics-rollup": "20 0 * * *",
  "image-check": "0 4 * * *",
  "update-check": "30 4 * * *",
}
BUILTINS = (*EVERY, ScheduledBackupJob.name)


def builtin_schedules(ctx: KelsoCtx) -> dict[str, str | None]:
  """Each of kelso's own jobs and its schedule; None for one never scheduled."""
  return {**EVERY, ScheduledBackupJob.name: ctx.config.backup.schedule}


def set_builtin_enabled(ctx: KelsoCtx, verb: str, enabled: bool) -> None:
  """Caller holds the kelso lock."""
  if verb == ScheduledBackupJob.name:
    raise ValueError(
      "Scheduled backups follow `schedule` under [backup] in config.toml; "
      "set or remove it there to turn them on or off"
    )
  if verb not in EVERY:
    raise ValueError(
      f"{verb!r} is not one of kelso's scheduled jobs: {', '.join(EVERY)}"
    )
  ctx.kelso_db.set_builtin_disabled(verb, not enabled)
  logger.info("%s %s", "Enabled" if enabled else "Disabled", verb)


class JobRunner:
  def __init__(
    self, ctx_factory: Callable[[], KelsoCtx], *, startup_jobs: bool = True
  ) -> None:
    self._ctx_factory = ctx_factory
    self._jobs: dict[str, Job] = {}
    self._queue: queue.Queue[str] = queue.Queue()
    self._lock = threading.Lock()
    self._thread: threading.Thread | None = None
    self._last: dict[str, Job] = {}
    self._started = datetime.now()
    # When kelsod last submitted each of EVERY; none yet means due at once.
    self._ran: dict[str, datetime] = (
      {} if startup_jobs else dict.fromkeys(EVERY, self._started)
    )
    self._sched_thread: threading.Thread | None = None

  def start(self) -> None:
    if self._thread is not None:
      raise RuntimeError("JobRunner is already running")
    self._thread = threading.Thread(target=self._work, name="kelso-jobs", daemon=True)
    self._thread.start()
    self._sched_thread = threading.Thread(
      target=self._schedule, name="kelso-jobs-sched", daemon=True
    )
    self._sched_thread.start()

  def submit(
    self, verb: str, args: dict[str, str], ctx: KelsoCtx, *, started_by: str
  ) -> dict[str, Any]:
    spec = JOBS.get(verb)
    if spec is None:
      known = ", ".join(sorted(JOBS))
      raise ValueError(f"Unknown verb {verb!r}; known verbs are: {known}")
    job = spec.prepare(args, ctx, started_by=started_by)
    with self._lock:
      if spec.own_thread and self._busy_with(verb, args):
        raise ValueError(f"{verb} is already running")
      self._jobs[job.id] = job
      if verb in BUILTINS:
        self._last[verb] = job
      self._trim()
      payload = job.as_dict()
    if spec.own_thread and self._thread is not None:
      threading.Thread(
        target=self._run, args=(job.id,), name=f"kelso-{verb}", daemon=True
      ).start()
    else:
      self._queue.put(job.id)
    return payload

  def builtins(self, ctx: KelsoCtx) -> list[dict[str, Any]]:
    disabled = ctx.kelso_db.disabled_builtins()
    due = self._due(ctx, datetime.now())
    with self._lock:
      last = {verb: job.as_dict() for verb, job in self._last.items()}
    rows = []
    for verb, schedule in builtin_schedules(ctx).items():
      enabled = verb not in disabled
      rows.append(
        {
          "verb": verb,
          "description": JOBS[verb].description,
          "schedule": schedule,
          "every": describe(schedule) if schedule else None,
          "enabled": enabled,
          "can_disable": verb in EVERY,
          "next_at": _utc(due[verb]) if schedule and enabled else None,
          "last": last.get(verb),
        }
      )
    return rows

  def get(self, job_id: str) -> dict[str, Any] | None:
    with self._lock:
      job = self._jobs.get(job_id)
      return job.as_dict() if job else None

  def list(self) -> list[dict[str, Any]]:
    with self._lock:
      return [job.as_dict() for job in reversed(list(self._jobs.values()))]

  def run_pending(self) -> int:
    if self._thread is not None:
      raise RuntimeError("JobRunner has a worker thread; it drains the queue")
    count = 0
    while True:
      try:
        job_id = self._queue.get_nowait()
      except queue.Empty:
        return count
      self._run(job_id)
      count += 1

  def _work(self) -> None:
    while True:
      self._run(self._queue.get())

  def _schedule(self) -> None:
    while True:
      try:
        self._submit_due(self._ctx_factory())
      except Exception:  # noqa: BLE001 - a bad check must not kill the scheduler
        logger.exception("could not check kelso's schedule")
      # Schedules are to the minute: look again as the next one starts.
      time.sleep(60 - datetime.now().second)

  def _due(self, ctx: KelsoCtx, now: datetime) -> dict[str, datetime]:
    due = {
      verb: CronSchedule.parse(text).next_after(self._ran[verb])
      if verb in self._ran
      else now
      for verb, text in EVERY.items()
    }
    backup = next_backup_at(ctx, since=self._started)
    if backup is not None:
      due[ScheduledBackupJob.name] = backup
    return due

  def _submit_due(self, ctx: KelsoCtx) -> None:
    disabled = ctx.kelso_db.disabled_builtins()
    now = datetime.now()
    for verb, at in self._due(ctx, now).items():
      if at > now or verb in disabled:
        continue
      self._ran[verb] = now
      with self._lock:
        if self._busy_with(verb, {}):
          continue
      try:
        self.submit(verb, {}, ctx, started_by=BY_KELSOD)
      except Exception:  # noqa: BLE001 - a missed run must not kill the scheduler
        logger.exception("could not submit scheduled %s", verb)

  def _busy_with(self, verb: str, args: dict[str, str]) -> bool:
    """Caller holds self._lock."""
    return any(
      job.name == verb and job.args == args and job.state in (QUEUED, RUNNING)
      for job in self._jobs.values()
    )

  def _run(self, job_id: str) -> None:
    with self._lock:
      job = self._jobs.get(job_id)
      if job is None:
        return
    # A fresh context per job, exactly as a CLI invocation would build one:
    # nothing a job sees is carried over from the one before it.
    try:
      job.execute(self._ctx_factory())
    except (ValueError, RuntimeError):
      pass
    except Exception:  # noqa: BLE001 - a crashed worker would strand every later job
      logger.exception("job %s (%s) raised", job_id, job.name)
      if job.state != FAILED:
        job.state = FAILED
        job.error = job.error or "job failed"

  def _trim(self) -> None:
    if len(self._jobs) <= MAX_HISTORY:
      return
    for job_id in list(self._jobs):
      if len(self._jobs) <= MAX_HISTORY:
        return
      if self._jobs[job_id].state in (DONE, FAILED):
        del self._jobs[job_id]


def _utc(local: datetime | None) -> str | None:
  if local is None:
    return None
  return local.astimezone(UTC).isoformat(timespec="seconds")
