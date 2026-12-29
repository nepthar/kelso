from __future__ import annotations

import io
import json
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil

from kelso.lib.apps import AppID
from kelso.lib.docker import sink_output

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

logger = logging.getLogger("kelso.activity")

output_sink: ContextVar[io.TextIOBase | None] = ContextVar(
  "activity_output", default=None
)

KEEP_RUNS = 50

# Not `apps/kelso/run`: that would belong to an app named "kelso".
KELSO_DIR = "kelso"

# One path segment: the API reads run files by this name.
FILENAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.log")

OK = "ok"
ERROR = "error"
DETACHED = "detached"
RUNNING = "running"
KILLED = "killed"
DETACH_NOTE = "\n[kelso] detaching from running activity after 5 minutes\n"

# Runs recorded before `started_by` existed read back as "".
BY_KELSOD = "kelsod"
BY_CRON = "cron"
BY_CLI = "cli"


def _index_key(app_id: AppID | None) -> str:
  return f"apps/{app_id}/run" if app_id else f"{KELSO_DIR}/run"


def _run_file(
  directory: Path, started: datetime, verb: str, app_id: AppID | None
) -> Path:
  stamp = started.strftime("%Y-%m-%dT%H%M%SZ")
  middle = f"{app_id}." if app_id else ""
  path = directory / f"{stamp}.{middle}{verb}.log"
  counter = 2
  while path.exists():
    path = directory / f"{stamp}.{middle}{verb}-{counter}.log"
    counter += 1
  return path


def _run_header(
  verb: str,
  app_id: AppID | None,
  started: datetime,
  args: dict[str, str],
) -> str:
  who = f" {app_id}" if app_id else ""
  lines = [
    f"# kelso {verb}{who}",
    f"# started {started.isoformat(timespec='seconds')}",
    f"# pid {os.getpid()}",
  ]
  arg_text = " ".join(f"{k}={v}" for k, v in sorted(args.items()))
  if arg_text:
    lines.append(f"# args: {arg_text}")
  return "\n".join(lines) + "\n\n"


def _run_trailer(status: str, finished: datetime, duration_ms: int) -> str:
  return (
    f"# — {status} · finished {finished.isoformat(timespec='seconds')}"
    f" · {duration_ms / 1000:.1f}s\n"
  )


def _new_relpath(
  ctx: KelsoCtx, app_id: AppID | None, started: datetime, verb: str
) -> str:
  directory = ctx.config.activity_root
  directory.mkdir(parents=True, exist_ok=True)
  return _run_file(directory, started, verb, app_id).name


def begin_run(
  ctx: KelsoCtx,
  verb: str,
  args: dict[str, str],
  *,
  app_id: AppID | None,
  started: datetime,
) -> str:
  relpath = _new_relpath(ctx, app_id, started, verb)
  path = ctx.config.activity_root / relpath
  path.write_text(_run_header(verb, app_id, started, args))
  return relpath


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
  duration_ms = max(0, int((finished - started).total_seconds() * 1000))
  with open(path, "a", encoding="utf-8") as f:
    f.write(_run_trailer(status, finished, duration_ms))
  ctx.activity_log.write(
    _index_key(app_id),
    json.dumps(
      {
        "verb": verb,
        "args": args or {},
        "status": status,
        "ms": duration_ms,
        "log": relpath,
        "started_by": started_by,
      },
      separators=(",", ":"),
    ),
  )
  _prune(path.parent)


# For output the activity log must keep even where the CLI leaves docker's own
# output on the terminal.
@contextmanager
def capture_docker_output() -> Iterator[None]:
  sink = output_sink.get()
  if sink is None:
    yield
    return
  with sink_output(sink):
    yield


class Detached(RuntimeError):
  pass


def _prune(directory: Path) -> None:
  files = sorted(p for p in directory.iterdir() if p.suffix == ".log")
  for stale in files[: max(0, len(files) - KEEP_RUNS)]:
    try:
      stale.unlink()
    except OSError as e:  # pragma: no cover - a prune must never fail a run
      logger.warning("could not prune %s: %s", stale, e)


def list_runs(
  ctx: KelsoCtx,
  *,
  app: str | None = None,
  verb: str | None = None,
  limit: int = 20,
) -> list[dict[str, Any]]:
  key = _index_key(AppID(app)) if app and app != KELSO_DIR else None
  runs: list[dict[str, Any]] = []
  for record_key, entry in ctx.activity_log.history(suffix="/run"):
    if key is not None and record_key != key:
      continue
    if app == KELSO_DIR and record_key != _index_key(None):
      continue
    try:
      record = json.loads(entry.value)
    except json.JSONDecodeError:
      continue
    if verb is not None and record.get("verb") != verb:
      continue
    relpath = record.get("log", "")
    app_id = record_key.removeprefix("apps/").removesuffix("/run")
    runs.append(
      {
        "ts": entry.ts,
        "app_id": None if record_key == _index_key(None) else app_id,
        "verb": record.get("verb", ""),
        "args": record.get("args", {}),
        "status": record.get("status", ""),
        "duration_ms": record.get("ms"),
        "log": relpath,
        "started_by": record.get("started_by", ""),
        "available": bool(relpath) and (ctx.config.activity_root / relpath).is_file(),
      }
    )
  runs.reverse()
  return runs[: max(0, limit)]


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
  if not FILENAME_RE.fullmatch(filename):
    raise ValueError(f"No run log named {filename!r}")
  path = (ctx.config.activity_root / filename).resolve()
  root = ctx.config.activity_root.resolve()
  if not path.is_relative_to(root) or not path.is_file():
    raise ValueError(f"No run log named {filename!r}")
  return path.read_text()
