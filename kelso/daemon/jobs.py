import logging
import queue
import threading
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from kelso.action import Action
from kelso.daemon.scheduler import Scheduler
from kelso.daemon.verbs import VERBS, validate
from kelso.lib.activity import BY_KELSOD
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.operations.maintenance import BUILTINS

MAX_HISTORY = 200
logger = logging.getLogger("kelso.jobs")

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"


def _now() -> str:
  return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Job:
  verb: str
  args: dict[str, str]
  started_by: str
  _lock: threading.Lock = field(repr=False)
  scheduled: bool = False
  id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
  created_at: str = field(default_factory=_now)
  state: str = QUEUED
  started_at: str | None = None
  finished_at: str | None = None
  log: str | None = None
  error: str | None = None

  def flag(self, key: str) -> bool:
    return self.args.get(key) in ("1", "true", "yes")

  @contextmanager
  def action(
    self, ctx: KelsoCtx, app: AppID | None = None, *, quiet_on_schedule: bool = False
  ) -> Generator[None]:
    if quiet_on_schedule and self.scheduled:
      yield
      return
    with Action(
      ctx, self.verb, app=app, args=self.args, started_by=self.started_by
    ) as action:
      with self._lock:
        self.log = action.log
      yield

  def as_dict(self) -> dict[str, Any]:
    return {
      "id": self.id,
      "verb": self.verb,
      "args": dict(self.args),
      "state": self.state,
      "error": self.error,
      "created_at": self.created_at,
      "started_at": self.started_at,
      "finished_at": self.finished_at,
      "log": self.log,
      "started_by": self.started_by,
    }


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
    self.scheduler = Scheduler(ctx_factory, self._scheduled, startup_jobs)

  def start(self) -> None:
    if self._thread is not None:
      raise RuntimeError("JobRunner is already running")
    self._thread = threading.Thread(target=self._work, name="kelso-jobs", daemon=True)
    self._thread.start()
    threading.Thread(
      target=self.scheduler.run, name="kelso-jobs-sched", daemon=True
    ).start()

  def _scheduled(self, verb: str) -> None:
    self.submit(verb, {}, started_by=BY_KELSOD, scheduled=True)

  def submit(
    self, verb: str, args: dict[str, str], *, started_by: str, scheduled: bool = False
  ) -> dict[str, Any]:
    args = dict(args)
    spec = validate(verb, args)
    job = Job(verb, args, started_by, self._lock, scheduled)
    with self._lock:
      if scheduled or spec.own_thread:
        for other in self._jobs.values():
          if (
            other.verb == verb
            and other.args == args
            and other.state in (QUEUED, RUNNING)
          ):
            if scheduled:
              return other.as_dict()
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
    with self._lock:
      last = {verb: job.as_dict() for verb, job in self._last.items()}
    return self.scheduler.builtins(ctx, last)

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

  def _run(self, job_id: str) -> None:
    with self._lock:
      job = self._jobs[job_id]
      job.started_at = _now()
      job.state = RUNNING
    error = None
    try:
      VERBS[job.verb].run(self._ctx_factory(), job)
    except (ValueError, RuntimeError) as e:
      error = str(e)
      if not job.log:
        logger.warning("%s failed: %s", job.verb, e)
    except Exception as e:  # noqa: BLE001 - keep the worker available for the next job
      logger.exception("job %s (%s) raised", job.id, job.verb)
      error = f"{type(e).__name__}: {e}"
    with self._lock:
      job.error = error
      job.finished_at = _now()
      job.state = DONE if error is None else FAILED
      self._trim()

  def _trim(self) -> None:
    if len(self._jobs) <= MAX_HISTORY:
      return
    for job_id in list(self._jobs):
      if len(self._jobs) <= MAX_HISTORY:
        return
      if self._jobs[job_id].state in (DONE, FAILED):
        del self._jobs[job_id]
