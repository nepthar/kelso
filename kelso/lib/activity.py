from __future__ import annotations

import io
import json
import logging
import os
import re
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TextIO

import psutil

from kelso.lib.apps import AppID
from kelso.lib.docker import sink_output

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

logger = logging.getLogger("kelso.activity")

_running: ContextVar[Activity | None] = ContextVar("activity", default=None)

# Output files kept. The logtab index outlives them.
KEEP_RUNS = 50

# Index key for runs that name no app. Distinct from `apps/kelso/run`,
# which would belong to an app literally named "kelso".
KELSO_DIR = "kelso"

# What a run file may be called: the timestamp-verb names `begin_run` builds.
# One path segment, no separators -- the API reads files by this name.
FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.log")

OK = "ok"
ERROR = "error"
DETACHED = "detached"
RUNNING = "running"
KILLED = "killed"
DETACH_NOTE = "\n[kelso] detaching from running activity after 5 minutes\n"

# Who started a run, as `started_by` records it.
BY_KELSOD = "kelsod"  # kelsod's own startup and schedule
BY_CRON = "cron"  # a cron job kelsod's tick found due
BY_CLI = "cli"


def _index_key(app_id: AppID | None) -> str:
  return f"apps/{app_id}/run" if app_id else f"{KELSO_DIR}/run"


def begin_run(
  ctx: KelsoCtx,
  verb: str,
  args: dict[str, str],
  *,
  app_id: AppID | None,
  started: datetime,
) -> str:
  directory = ctx.config.activity_root
  directory.mkdir(parents=True, exist_ok=True)
  stem = f"{started:%Y-%m-%dT%H%M%SZ}.{f'{app_id}.' if app_id else ''}{verb}"
  path, counter = directory / f"{stem}.log", 2
  # A second run of one verb in the same second must not append to the first's.
  while path.exists():
    path = directory / f"{stem}-{counter}.log"
    counter += 1
  lines = [
    f"# kelso {verb}{f' {app_id}' if app_id else ''}",
    f"# started {started.isoformat(timespec='seconds')}",
    f"# pid {os.getpid()}",
  ]
  if args:
    lines.append("# args: " + " ".join(f"{k}={v}" for k, v in sorted(args.items())))
  path.write_text("\n".join(lines) + "\n\n")
  return path.name


def finish_run(
  ctx: KelsoCtx,
  relpath: str,
  verb: str,
  *,
  app_id: AppID | None,
  status: str,
  started: datetime,
  finished: datetime,
  started_by: str,
  args: dict[str, str] | None = None,
) -> None:
  path = ctx.config.activity_root / relpath
  path.parent.mkdir(parents=True, exist_ok=True)
  ms = max(0, int((finished - started).total_seconds() * 1000))
  with open(path, "a", encoding="utf-8") as f:
    at = finished.isoformat(timespec="seconds")
    f.write(f"# — {status} · finished {at} · {ms / 1000:.1f}s\n")
  record = {"verb": verb, "args": args or {}, "status": status, "ms": ms}
  record |= {"log": relpath, "started_by": started_by}
  ctx.activity_log.write(_index_key(app_id), json.dumps(record, separators=(",", ":")))
  files = sorted(p for p in path.parent.iterdir() if p.suffix == ".log")
  for stale in files[: max(0, len(files) - KEEP_RUNS)]:
    try:
      stale.unlink()
    except OSError as e:  # pragma: no cover - a prune must never fail a run
      logger.warning("could not prune %s: %s", stale, e)


@contextmanager
def _capture_kelso_logging(stream: io.TextIOBase) -> Iterator[None]:
  handler = logging.StreamHandler(stream)
  handler.setLevel(logging.INFO)
  formatter = logging.Formatter(
    "%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%SZ"
  )
  formatter.converter = time.gmtime
  handler.setFormatter(formatter)
  kelso_logger = logging.getLogger("kelso")
  previous_level = kelso_logger.level
  if kelso_logger.getEffectiveLevel() > logging.INFO:
    kelso_logger.setLevel(logging.INFO)
  kelso_logger.addHandler(handler)
  try:
    yield
  finally:
    kelso_logger.removeHandler(handler)
    kelso_logger.setLevel(previous_level)


class _Sink(io.TextIOBase):
  def __init__(self, *streams: TextIO | None) -> None:
    self._streams = [stream for stream in streams if stream is not None]

  def write(self, s: str) -> int:
    for stream in self._streams:
      stream.write(s)
      stream.flush()
    return len(s)

  def flush(self) -> None:
    for stream in self._streams:
      stream.flush()


class Detached(RuntimeError):
  pass


class Activity:
  """A block whose kelso log lines and docker output are kept as one run."""

  def __init__(
    self,
    ctx: KelsoCtx,
    verb: str,
    *,
    started_by: str,
    app: AppID | str | None = None,
    args: dict[str, str] | None = None,
    echo: TextIO | None = None,
    echo_logs: bool = True,
    capture_docker: bool = True,
  ) -> None:
    self.ctx, self.verb, self.started_by = ctx, verb, started_by
    self.echo, self.echo_logs, self.capture_docker = echo, echo_logs, capture_docker
    self.app = _as_app_id(app)
    self.args = dict(args or {})
    # Set once the file exists; `None` means the run never got that far.
    self.log: str | None = None
    self.error: str | None = None

  def __enter__(self) -> Activity:
    running = _running.get()
    if running is not None:
      raise RuntimeError(
        f"{self.verb} cannot record an activity inside {running.verb}'s"
      )
    self._started = datetime.now(UTC)
    self.log = begin_run(
      self.ctx, self.verb, self.args, app_id=self.app, started=self._started
    )
    self._file = open(  # noqa: SIM115 - closed in __exit__
      self.ctx.config.activity_root / self.log, "a", encoding="utf-8", buffering=1
    )
    self._sink = _Sink(self._file, self.echo)
    self._stack = ExitStack()
    logs = self._sink if self.echo_logs else _Sink(self._file)
    self._stack.enter_context(_capture_kelso_logging(logs))
    if self.capture_docker:
      self._stack.enter_context(sink_output(self._sink))
    self._token = _running.set(self)
    return self

  def __exit__(self, exc_type, exc, tb) -> bool:
    _running.reset(self._token)
    detached = isinstance(exc, Detached)
    succeeded = isinstance(exc, SystemExit) and exc.code in (0, None)
    self._stack.close()
    # IOBase flushes on garbage collection, so close it while its file is open.
    self._sink.close()
    if exc is not None and not (detached or succeeded):
      # To the file only: an attended caller prints it to the terminal itself.
      self.error = _describe(exc)
      self._file.write(f"Error: {self.error}\n")
    if detached:
      _Sink(self._file, self.echo).write(DETACH_NOTE)
    self._file.close()
    try:
      finish_run(
        self.ctx,
        self.log,
        self.verb,
        app_id=self.app,
        status=DETACHED if detached else ERROR if self.error else OK,
        args=self.args,
        started=self._started,
        finished=datetime.now(UTC),
        started_by=self.started_by,
      )
    except Exception:  # noqa: BLE001 - a log failure must not hide the block's own error
      logger.exception("could not record activity for `%s`", self.verb)
    return detached


def _as_app_id(app: AppID | str | None) -> AppID | None:
  try:
    return AppID(app) if app else None
  except ValueError:
    return None


def _describe(exc: BaseException) -> str:
  if isinstance(exc, ValueError | RuntimeError):
    return str(exc)
  if isinstance(exc, SystemExit):
    return f"exited with status {exc.code}"
  return f"{type(exc).__name__}: {exc}"


def list_runs(
  ctx: KelsoCtx,
  *,
  app: str | None = None,
  verb: str | None = None,
  limit: int = 20,
) -> list[dict[str, Any]]:
  want = _index_key(None if app == KELSO_DIR else AppID(app)) if app else None
  runs: list[dict[str, Any]] = []
  for key, entry in ctx.activity_log.history(suffix="/run"):
    if want not in (None, key):
      continue
    try:
      record = json.loads(entry.value)
    except json.JSONDecodeError:
      continue
    if verb is not None and record.get("verb") != verb:
      continue
    relpath = record.get("log", "")
    app_id = key.removeprefix("apps/").removesuffix("/run")
    runs.append(
      {
        "ts": entry.ts,
        "app_id": None if key == _index_key(None) else app_id,
        "verb": record.get("verb", ""),
        "args": record.get("args", {}),
        "status": record.get("status", ""),
        "duration_ms": record.get("ms"),
        "log": relpath,
        "started_by": record.get("started_by", ""),
        "available": bool(relpath) and (ctx.config.activity_root / relpath).is_file(),
      }
    )
  return runs[::-1][: max(0, limit)]


def run_state(text: str) -> str:
  last = text.rstrip().rsplit("\n", 1)[-1]
  ended = re.fullmatch(r"# — (\w+) · finished .*", last)
  if ended:
    return ended[1]
  pid = re.search(r"^# pid (\d+)$", text, re.M)
  started = re.search(r"^# started (\S+)$", text, re.M)
  alive = (
    pid
    and started
    and psutil.pid_exists(int(pid[1]))
    and datetime.fromisoformat(started[1]).timestamp() >= psutil.boot_time()
  )
  return RUNNING if alive else KILLED


def read_run_log(ctx: KelsoCtx, filename: str) -> str:
  root = ctx.config.activity_root.resolve()
  path = (root / filename).resolve()
  ok = FILENAME_RE.fullmatch(filename) and path.is_relative_to(root)
  if not ok or not path.is_file():
    raise ValueError(f"No run log named {filename!r}")
  return path.read_text()
