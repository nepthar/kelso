import logging
import queue
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import schedule

from kelso.jobs.backup import BackupJob, DeleteBackupJob, ScheduledBackupJob
from kelso.jobs.cleanup import CleanupJob
from kelso.jobs.cmd import CmdJob
from kelso.jobs.cron import CronJob, CronTickJob
from kelso.jobs.image_check import ImageCheckJob
from kelso.jobs.job import DONE, FAILED, QUEUED, RUNNING, Job
from kelso.jobs.load import LoadJob
from kelso.jobs.metrics import HostMetricsJob, VolumeMetricsJob
from kelso.jobs.remove import RmJob, UnloadJob
from kelso.jobs.repo import RepoAddJob, RepoRemoveJob, RepoUpdateJob
from kelso.jobs.restart import RestartJob
from kelso.jobs.restore import RestoreJob
from kelso.jobs.start import StartJob
from kelso.jobs.stop import StopJob
from kelso.jobs.update import UpdateJob
from kelso.jobs.updown import DownJob, UpJob
from kelso.lib.activity import BY_KELSOD
from kelso.lib.backup import backup_due, next_backup_at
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
  "cron-tick": CronTickJob,
  "cron": CronJob,
  "image-check": ImageCheckJob,
  "cleanup": CleanupJob,
}

# Kelso's own upkeep, by verb: minutes between runs. `scheduled-backup` is one
# too, on the [backup] schedule instead.
EVERY = {
  "host-metrics": 5,
  "cron-tick": 5,
  "volume-metrics": 60,
  "image-check": 24 * 60,
}
BUILTINS = (*EVERY, ScheduledBackupJob.name)


def set_builtin_enabled(ctx: KelsoCtx, verb: str, enabled: bool) -> None:
  """Caller holds the kelso lock."""
  if verb not in BUILTINS:
    raise ValueError(
      f"{verb!r} is not one of kelso's scheduled jobs: {', '.join(BUILTINS)}"
    )
  at = datetime.now(UTC).isoformat(timespec="seconds")
  ctx.kelso_db.set_scheduled(verb, enabled=enabled, at=at)
  logger.info("%s %s", "Enabled" if enabled else "Disabled", verb)


def builtin_schedule(submit: Callable[[str], None]) -> schedule.Scheduler:
  sched = schedule.Scheduler()
  for verb, minutes in EVERY.items():
    sched.every(minutes).minutes.do(submit, verb).tag(verb)
  return sched


class JobRunner:
  def __init__(self, ctx_factory: Callable[[], KelsoCtx]) -> None:
    self._ctx_factory = ctx_factory
    self._jobs: dict[str, Job] = {}
    self._queue: queue.Queue[str] = queue.Queue()
    self._lock = threading.Lock()
    self._thread: threading.Thread | None = None
    self._last: dict[str, Job] = {}
    self._started = datetime.now()
    self._sched = builtin_schedule(self._submit_scheduled)
    self._sched.every().minute.do(self._backup_if_due)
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
    if spec.own_thread and self._busy_with(verb, args):
      raise ValueError(f"{verb} is already running")
    job = spec.prepare(args, ctx, started_by=started_by)
    with self._lock:
      self._jobs[job.id] = job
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
    next_run = {tag: job.next_run for job in self._sched.get_jobs() for tag in job.tags}
    next_run[ScheduledBackupJob.name] = next_backup_at(ctx, since=self._started)
    with self._lock:
      last = {verb: job.as_dict() for verb, job in self._last.items()}
    rows = []
    for verb in BUILTINS:
      enabled = ctx.kelso_db.scheduled(verb)[0]
      rows.append(
        {
          "verb": verb,
          "description": JOBS[verb].description,
          "minutes": EVERY.get(verb),
          "schedule": ctx.config.backup.schedule
          if verb == ScheduledBackupJob.name
          else None,
          "enabled": enabled,
          "next_at": _utc(next_run.get(verb)) if enabled else None,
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
    # Readers ignore readings over two hours old, so waiting a full interval
    # after a restart leaves sizes blank for up to an hour.
    self._sched.run_all()
    while True:
      self._sched.run_pending()
      time.sleep(1)

  def _backup_if_due(self) -> None:
    try:
      ctx = self._ctx_factory()
      if backup_due(ctx, since=self._started, now=datetime.now()):
        self._submit_scheduled(ScheduledBackupJob.name)
    except Exception:  # noqa: BLE001 - a bad check must not kill the scheduler
      logger.exception("could not check the backup schedule")

  def _submit_scheduled(self, verb: str) -> None:
    if self._busy_with(verb, {}):
      return
    try:
      ctx = self._ctx_factory()
      if not ctx.kelso_db.scheduled(verb)[0]:
        return
      self.submit(verb, {}, ctx, started_by=BY_KELSOD)
    except Exception:  # noqa: BLE001 - a missed tick must not kill the scheduler
      logger.exception("could not submit scheduled %s", verb)

  def _busy_with(self, verb: str, args: dict[str, str]) -> bool:
    with self._lock:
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
