"""Kelso verbs as jobs: checked when submitted, run later by kelsod's JobRunner.

A verb is a function of a ctx and its arguments, all strings; the ones without a
default are required. What it does before its first `yield` is the check, made when
the job is submitted: it yields the app the job is about, or None, and is sent the
ctx to run with. A verb with nothing to check is a plain function. What a verb
returns is logged as the job's result.

Every verb takes the name of something that already exists -- an app id, a repo
name, a `command` the app's manifest declares -- or, for `repo-add`, a github://
url. None takes a manifest or a filesystem path: those define what an app *is*,
which means arbitrary bind mounts, which means root. Path-style `load` and local
repos stay CLI-only; `app_target` is where the refusal happens.
"""

from __future__ import annotations

import inspect
import logging
import queue
import shlex
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TextIO

from kelso.lib import backup as backup_lib
from kelso.lib import lifecycle
from kelso.lib import repo as repo_lib
from kelso.lib.activity import BY_CRON, BY_KELSOD, Activity
from kelso.lib.apps import AppID
from kelso.lib.bundle import is_pathlike
from kelso.lib.config import load_config_file
from kelso.lib.cronexpr import CronSchedule, describe
from kelso.lib.image_check import check_images
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown
from kelso.lib.lifecycle.cron import tick
from kelso.lib.lifecycle.load import LoadTarget, load_target
from kelso.lib.lifecycle.run import require_command
from kelso.lib.metric import record_host_stats, record_volume_sizes
from kelso.lib.options import validate_option
from kelso.lib.receipt import published_urls
from kelso.lib.rollup import rollup_metrics
from kelso.lib.util import fmt_size

logger = logging.getLogger("kelso.jobs")

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"

MAX_HISTORY = 200

JOBS: dict[str, Verb] = {}


def _now() -> str:
  return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Verb:
  name: str
  description: str
  fn: Callable[..., Any]
  # Kelso's own schedule runs it without an activity log; a run anyone else
  # starts is recorded as usual.
  quiet: bool = False
  # Runs on a thread of its own rather than the queue, which it could hold up.
  own_thread: bool = False

  def prepare(self, args: dict[str, str], ctx: KelsoCtx, *, started_by: str) -> Job:
    """Check args and resolve what they name; raises before anything is queued."""
    params = dict(list(inspect.signature(self.fn).parameters.items())[1:])
    wants_who = params.pop("started_by", None) is not None
    for name in args:
      if name not in params:
        names = ", ".join(sorted(params)) or "(none)"
        raise ValueError(
          f"Verb {self.name!r} takes no argument {name!r}; it accepts: {names}"
        )
    for name, param in params.items():
      if param.default is param.empty and not args.get(name):
        raise ValueError(f"Verb {self.name!r} requires argument {name!r}")
    job = Job(self, args, started_by)
    kwargs = {**args, **({"started_by": started_by} if wants_who else {})}
    if inspect.isgeneratorfunction(self.fn):
      job.steps = self.fn(ctx, **kwargs)
      job.app = next(job.steps)
    else:
      job.steps = lambda ctx: self.fn(ctx, **kwargs)
    return job

  def call(
    self, args: dict[str, str], ctx: KelsoCtx, *, started_by: str, **echo: Any
  ) -> Job:
    job = self.prepare(args, ctx, started_by=started_by)
    job.execute(ctx, **echo)
    return job


def verb(name: str, description: str, **flags: bool):
  def register(fn):
    JOBS[name] = Verb(name, description, fn, **flags)
    return fn

  return register


class Job:
  def __init__(self, verb: Verb, args: dict[str, str], started_by: str) -> None:
    self.id: str = uuid.uuid4().hex[:12]
    self.verb = verb
    self.name = verb.name
    self.args = dict(args)
    self.started_by = started_by
    self.app: str | None = None
    # The verb's generator, paused after its check, or a call of a plain verb.
    self.steps: Any = None
    self.state: str = QUEUED
    self.error: str | None = None
    self.log: str | None = None
    self.created_at: str = _now()
    self.started_at: str | None = None
    self.finished_at: str | None = None

  def as_dict(self) -> dict[str, Any]:
    return {
      "id": self.id,
      "verb": self.name,
      "args": dict(self.args),
      "state": self.state,
      "error": self.error,
      "created_at": self.created_at,
      "started_at": self.started_at,
      "finished_at": self.finished_at,
      "log": self.log,
      "started_by": self.started_by,
    }

  def execute(
    self, ctx: KelsoCtx, *, echo: TextIO | None = None, echo_logs: bool = True
  ) -> None:
    self.state = RUNNING
    self.started_at = _now()
    activity = None
    if not (self.verb.quiet and self.started_by == BY_KELSOD):
      activity = Activity(
        ctx,
        self.name,
        app=self.app,
        args=self.args,
        echo=echo,
        echo_logs=echo_logs,
        started_by=self.started_by,
      )
    try:
      with activity or nullcontext():
        self.log = activity.log if activity else None
        result = self._run(ctx)
        if result:
          logger.info(result)
      self.state = DONE
    except BaseException as e:
      self.state = FAILED
      if activity is None and isinstance(e, Exception):
        self.error = str(e)
        logger.warning("%s failed: %s", self.name, e)
      raise
    finally:
      if activity is not None:
        self.log = activity.log
        self.error = activity.error
      self.finished_at = _now()

  def _run(self, ctx: KelsoCtx) -> str | None:
    if callable(self.steps):
      return self.steps(ctx)
    try:
      self.steps.send(ctx)
    except StopIteration as done:
      return done.value
    return None


def app_target(ctx: KelsoCtx, raw: str, *, force: bool = False) -> LoadTarget:
  # A path defines what an app is, which is root: verbs never take one.
  if is_pathlike(raw):
    raise ValueError(f'No app matching "{raw}" found: verbs name apps, not paths')
  return load_target(ctx, raw, force=force)


def _yes(raw: str) -> bool:
  return raw in ("1", "true", "yes")


def _with_urls(heading: str, result, ctx: KelsoCtx) -> str:
  urls = published_urls(result.spec, result.run_data, ctx)
  return "\n".join([heading, *(f"  {url}" for url in urls)])


@verb("start", "Start an app, loading it first if needed")
def start(ctx: KelsoCtx, app, force=""):
  target = app_target(ctx, app, force=_yes(force))
  ctx = yield (app := target.app_id)
  return _with_urls(f"Started {app}", lifecycle.start(app, ctx, target.bundle), ctx)


@verb("load", "Load or re-load an app from its bundle, restarting it if running")
def load(ctx: KelsoCtx, app, force=""):
  target = app_target(ctx, app, force=_yes(force))
  ctx = yield (app := target.app_id)
  bundle = target.require_bundle()
  result = lifecycle.reload_app(app, bundle, ctx)
  lines = [
    f"Loaded {app} at {ctx.run_path(app)}",
    f"  from {lifecycle.load_source(target, bundle, ctx)}",
  ]
  if result.was_running:
    lines.append(f"Restarted {app}")
  lines += [
    f"  volume {name} is no longer declared in the manifest; its link is gone "
    f"but its data was left in place"
    for name in result.load.dropped_volumes
  ]
  return "\n".join(lines)


@verb("stop", "Stop a running app")
def stop(ctx: KelsoCtx, app):
  ctx = yield (app := ctx.resolve_app_id(app, prefer_loaded=True))
  lifecycle.stop(app, ctx)
  return f"Stopped {app}"


@verb("restart", "Stop an app and start it again, applying any config changes")
def restart(ctx: KelsoCtx, app):
  ctx = yield (app := ctx.resolve_app_id(app, prefer_loaded=True))
  return _with_urls(f"Restarted {app}", lifecycle.restart(app, ctx), ctx)


@verb("update", "Update an app from its source, backing it up first")
def update(ctx: KelsoCtx, app):
  ctx = yield (app := ctx.resolve_app_id(app, prefer_loaded=True))
  return lifecycle.update(app, ctx).summary(app)


_TIERS = {"": lifecycle.RM, "reset": lifecycle.RESET, "purge": lifecycle.PURGE}


def _remove(ctx: KelsoCtx, app, mode):
  ctx = yield (app := ctx.resolve_app_id(app))
  lifecycle.rm(lifecycle.removal_plan(app, ctx, mode=mode), ctx)
  return f"{mode}: {app}"


@verb("unload", "Stop an app and remove its loaded copy, keeping data and config")
def unload(ctx: KelsoCtx, app):
  return (yield from _remove(ctx, app, lifecycle.UNLOAD))


@verb("rm", "Remove a stopped app; tier reset or purge takes more")
def rm(ctx: KelsoCtx, app, tier=""):
  if tier not in _TIERS:
    known = ", ".join(t for t in _TIERS if t)
    raise ValueError(f"tier {tier!r} is not one of: {known}")
  return (yield from _remove(ctx, app, _TIERS[tier]))


@verb("cmd", "Run a command declared in an app's manifest")
def cmd(ctx: KelsoCtx, app, command, args=""):
  app = ctx.resolve_app_id(app)
  try:
    extra = shlex.split(args)
  except ValueError as e:
    raise ValueError(f"Could not parse arguments: {e}") from e
  require_command(app, command, ctx)
  ctx = yield app
  code = lifecycle.run_command(app, command, extra, ctx)
  if code != 0:
    raise ValueError(f"Command {command!r} for {app} exited with status {code}")
  return f"Ran command {command!r} for {app}"


def _group(raw: str, default: int) -> int:
  if not raw:
    return default
  validate_option("start_group", raw)
  return int(raw)


def _raise_problems(problems: list[str]) -> None:
  if problems:
    raise RuntimeError("; ".join(problems))


@verb("up", "Start apps by start_group, 1 to N (default 9); stops nothing")
def up(ctx: KelsoCtx, group="", timeout="", resume=""):
  group = _group(group, 9)
  try:
    wait = float(timeout) if timeout else updown.DEFAULT_WAIT
  except ValueError:
    raise ValueError(f"timeout {timeout!r} is not a number of seconds") from None
  ctx = yield
  _raise_problems(updown.up(ctx, group, wait=wait, resume=_yes(resume)))


@verb("down", "Stop apps by start_group, 9 down to N+1 (default 0); starts nothing")
def down(ctx: KelsoCtx, group=""):
  group = _group(group, 0)
  ctx = yield
  _raise_problems(updown.down(ctx, group))


def _back_up(ctx: KelsoCtx, reason: str, apps: list[AppID] | None) -> None:
  result = backup_lib.run_backups(ctx, reason=reason, apps=apps)
  lines = [f"Backup {result.run}"]
  lines += [f"  backed up {app}" for app in result.backed_up]
  if result.created:
    lines.append(
      "  This is the first backup. Only the recovery phrase can read it: "
      "`kelso secret recovery-phrase` shows it."
    )
  logger.info("\n".join(lines))
  if result.failed:
    raise ValueError(
      "Could not back up:\n" + "\n".join(f"  {failure}" for failure in result.failed)
    )


@verb("backup", "Back up one app, or every app and kelso itself")
def backup(ctx: KelsoCtx, app=""):
  ctx = yield (app := ctx.resolve_app_id(app) if app else None)
  _back_up(ctx, backup_lib.MANUAL, [ctx.resolve_app_id(app)] if app else None)


BACKUP = "scheduled-backup"


@verb(BACKUP, "Back up every app and kelso itself, on the [backup] schedule")
def scheduled_backup(ctx: KelsoCtx):
  _back_up(ctx, backup_lib.SCHEDULED, None)


@verb("restore", "Put an app back as one of its backups holds it")
def restore(ctx: KelsoCtx, app, backup):
  app = AppID(app)
  lifecycle.find_backup(app, backup, backup_lib.repository(ctx))
  ctx = yield app
  restic = backup_lib.repository(ctx)
  plan = lifecycle.restore_plan(app, backup, ctx, restic)
  lifecycle.restore(plan, ctx, restic)
  return f"Restored {app} from backup {plan.backup.id}"


@verb("delete-backup", "Delete one of an app's backups")
def delete_backup(ctx: KelsoCtx, app, backup):
  app = AppID(app)
  lifecycle.find_backup(app, backup, backup_lib.repository(ctx))
  ctx = yield app
  restic = backup_lib.repository(ctx)
  backup_lib.delete(restic, lifecycle.find_backup(app, backup, restic))
  return f"Deleted backup {backup} of {app}"


def _contested(ctx: KelsoCtx) -> list[str]:
  fresh = KelsoCtx(load_config_file(ctx.config.config_path))
  return repo_lib.contested_lines(fresh)


@verb("repo-add", "Add a GitHub folder of apps as a repo, and mirror it")
def repo_add(ctx: KelsoCtx, url, name=""):
  url = url.strip()
  if not url.startswith(repo_lib.GITHUB_SCHEME):
    raise ValueError(
      f"repo-add takes a {repo_lib.GITHUB_SCHEME} url, not {url!r}.\n"
      f"  {repo_lib.USAGE}\n"
      f"A directory on this machine is added with `kelso repo add` instead."
    )
  # Before anything is written, so a malformed url never reaches config.toml.
  repo_lib.parse_github_url(url)
  ctx = yield
  result = repo_lib.add(ctx, url, name=name.strip())
  lines = [f"Added repo {result.repo.name} -> {result.repo.describe()}"]
  if (done := result.mirrored) is not None:
    lines.append(
      f"Mirrored {len(done.bundles)} apps at {done.sha[:8]} "
      f"({fmt_size(done.total_bytes)})"
    )
    lines += [f"  {app_id}" for app_id in done.bundles]
  return "\n".join(lines + _contested(ctx))


@verb("repo-update", "Bring mirrored repos up to whatever the remote holds now")
def repo_update(ctx: KelsoCtx, name=""):
  if name := name.strip():
    repo_lib.get(ctx, name)
  ctx = yield
  results = repo_lib.update(ctx, name)
  if not results:
    return "No mirrored repos to update."
  lines = [
    f"{r.name}: already at {r.sha[:8]}"
    if r.unchanged
    else f"{r.name}: {r.sha[:8]} ({len(r.bundles)} apps, {fmt_size(r.total_bytes)})"
    for r in results
  ]
  return "\n".join(lines + _contested(ctx))


@verb("repo-remove", "Drop a repo and the copy it mirrored")
def repo_remove(ctx: KelsoCtx, name):
  repo_lib.get(ctx, name := name.strip())
  ctx = yield
  result = repo_lib.remove(ctx, name)
  lines = [f"Removed repo {result.name}"]
  if result.bound:
    lines.append(
      f"These apps were loaded from it: {', '.join(result.bound)}. They keep "
      f"running -- what is loaded under var/run/ is already a copy -- but kelso "
      f"will no longer see updates for them."
    )
  return "\n".join(lines)


@verb("volume-metrics", "Record volume and kelso directory sizes", quiet=True)
def volume_metrics(ctx: KelsoCtx):
  return f"Recorded {record_volume_sizes(ctx)} volume size gauges"


@verb("host-metrics", "Record host and running-app resource gauges", quiet=True)
def host_metrics(ctx: KelsoCtx):
  return f"Recorded {record_host_stats(ctx)} host gauges"


@verb(
  "metrics-rollup",
  "Roll old metrics up to hourly and daily, and drop what is past keeping",
)
def metrics_rollup(ctx: KelsoCtx):
  for tier, n in rollup_metrics(ctx).items():
    logger.info("Wrote %d %s rollups", n, tier)


@verb("cron-tick", "Run the apps' cron jobs that are due", quiet=True, own_thread=True)
def cron_tick(ctx: KelsoCtx, started_by):
  ran = tick(ctx, by=f"cron tick ({started_by})", started_by=BY_CRON)
  if ran is None:
    return "Another cron tick is running; this one did nothing."
  if not ran:
    return "No cron jobs were due."
  for run in ran:
    logger.info("Ran %s of %s", run.name, run.app_id)


@verb(
  "image-check",
  "Check the loaded apps' images for newer builds",
  quiet=True,
  own_thread=True,
)
def image_check(ctx: KelsoCtx):
  found = check_images(ctx)
  if not found:
    return "No app has an image with a newer build."
  for app, images in found.items():
    logger.info("%s has a newer build of %s", app, ", ".join(images))


@verb(
  "cleanup",
  "Delete what no app needs any more; with temp, empty the temp and logs of "
  "stopped apps instead",
)
def cleanup(ctx: KelsoCtx, temp=""):
  what = lifecycle.TEMP_AND_LOGS if _yes(temp) else lifecycle.UNUSED
  with ctx.kelso_lock("cleanup"):
    plan = lifecycle.cleanup_plan(ctx, what)
  for item in plan.skipped:
    logger.info("Leaving the temp and logs of %s: it is running", item.app)
  if not plan.items:
    return "Nothing to clean up."
  lifecycle.cleanup(plan, ctx)
  return f"Freed up to {fmt_size(plan.size)}."


# Kelso's own upkeep: verb -> its cron schedule. `scheduled-backup` is one
# too, on the [backup] schedule in config.toml, which is its only switch.
EVERY = {
  "host-metrics": "*/5 * * * *",
  "cron-tick": "*/5 * * * *",
  "volume-metrics": "0 * * * *",
  "metrics-rollup": "20 0 * * *",
  "image-check": "0 4 * * *",
}
BUILTINS = (*EVERY, BACKUP)


def builtin_schedules(ctx: KelsoCtx) -> dict[str, str | None]:
  """Each of kelso's own jobs and its schedule; None for one never scheduled."""
  return {**EVERY, BACKUP: ctx.config.backup.schedule}


def set_builtin_enabled(ctx: KelsoCtx, verb: str, enabled: bool) -> None:
  """Caller holds the kelso lock."""
  if verb == BACKUP:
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
    at = backup_lib.next_backup_at(ctx, since=self._started)
    if at is not None:
      due[BACKUP] = at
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
