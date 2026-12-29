from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any, TextIO

from kelso.lib.activity import (
  DETACH_NOTE,
  DETACHED,
  ERROR,
  OK,
  Detached,
  begin_run,
  finish_run,
  output_sink,
)
from kelso.lib.apps import AppID
from kelso.lib.docker import sink_output
from kelso.lib.kelso import KelsoCtx
from kelso.lib.util import strip_terminal_codes

logger = logging.getLogger("kelso.action")
_running: ContextVar[Action | None] = ContextVar("activity", default=None)


# Independent workers can finish in a different order from the one they started in.
_log_lock = threading.Lock()
_captures = 0
_previous_level = logging.NOTSET


@contextmanager
def _capture_kelso_logging(owner: Action, stream: io.TextIOBase) -> Iterator[None]:
  global _captures, _previous_level
  handler = logging.StreamHandler(stream)
  handler.addFilter(lambda _record: _running.get() is owner)
  handler.setLevel(logging.INFO)
  formatter = logging.Formatter(
    "%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%SZ"
  )
  formatter.converter = time.gmtime
  handler.setFormatter(formatter)
  kelso_logger = logging.getLogger("kelso")
  with _log_lock:
    if not _captures:
      _previous_level = kelso_logger.level
      if kelso_logger.getEffectiveLevel() > logging.INFO:
        kelso_logger.setLevel(logging.INFO)
    _captures += 1
    kelso_logger.addHandler(handler)
  try:
    yield
  finally:
    with _log_lock:
      kelso_logger.removeHandler(handler)
      _captures -= 1
      if not _captures:
        kelso_logger.setLevel(_previous_level)


class _Sink(io.TextIOBase):
  def __init__(self, log: io.TextIOBase, echo: TextIO | None = None) -> None:
    self._log = log
    self._echo = echo

  def write(self, s: str) -> int:
    self._log.write(strip_terminal_codes(s))
    self._log.flush()
    if self._echo is not None:
      self._echo.write(s)
      self._echo.flush()
    return len(s)

  def flush(self) -> None:
    self._log.flush()
    if self._echo is not None:
      self._echo.flush()


class Action:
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
    self.ctx = ctx
    self.echo_logs = echo_logs
    self.capture_docker = capture_docker
    self.started_by = started_by
    self.verb = verb
    self.app = _as_app_id(app)
    self.args = dict(args or {})
    self.echo = echo
    self.log: str | None = None
    self.error: str | None = None
    self._started: datetime | None = None
    self._file: TextIO | None = None
    self._sink: _Sink | None = None
    self._stack: ExitStack | None = None
    self._token: Token | None = None

  def __enter__(self) -> Action:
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
    logs = self._sink if self.echo_logs else _Sink(self._file)
    self._stack = ExitStack()
    self._stack.enter_context(_capture_kelso_logging(self, logs))
    if self.capture_docker:
      self._stack.enter_context(sink_output(self._sink))
    else:
      self._stack.callback(output_sink.reset, output_sink.set(self._sink))
    self._token = _running.set(self)
    return self

  def __exit__(self, exc_type, exc, tb) -> bool:
    if self._token is not None:
      _running.reset(self._token)
      self._token = None
    detached = isinstance(exc, Detached)
    if detached or _succeeded(exc):
      exc = None
    if self._stack is not None:
      self._stack.close()
    if self._sink is not None:
      # IOBase flushes on garbage collection, so close it while its file is open.
      self._sink.close()
    if exc is not None:
      self.error = _describe(exc)
    if self._file is not None:
      # The file only: an attended caller prints the error itself.
      if self.error is not None:
        self._file.write(f"Error: {self.error}\n")
      if detached:
        self._file.write(DETACH_NOTE)
        if self.echo is not None:
          self.echo.write(DETACH_NOTE)
      self._file.close()
    self._sink = None
    self._file = None
    self._stack = None
    if self.log is not None and self._started is not None:
      try:
        finish_run(
          self.ctx,
          self.log,
          self.verb,
          app_id=self.app,
          status=DETACHED if detached else OK if exc is None else ERROR,
          args=self.args,
          started=self._started,
          finished=datetime.now(UTC),
          started_by=self.started_by,
        )
      except Exception:  # noqa: BLE001 - a log failure must not hide the block's own error
        logger.exception("could not record activity for `%s`", self.verb)
    return detached

  def write(self, text: str) -> None:
    if self._sink is None:
      raise RuntimeError(f"{self.verb} activity is not running")
    self._sink.write(text)

  def subprocess(
    self,
    cmd: list[str],
    *,
    parse_json: bool = False,
    env: dict[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
  ) -> Any:
    if self._sink is None:
      raise RuntimeError(f"{self.verb} activity is not running")
    run_env = {**os.environ, **env} if env else None
    if parse_json:
      result = subprocess.run(cmd, capture_output=True, text=True, env=run_env, cwd=cwd)
      if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(
          f"Command {cmd[0]!r} exited with status {result.returncode}"
          + (f": {detail}" if detail else "")
        )
      try:
        return json.loads(result.stdout)
      except ValueError as e:
        raise RuntimeError(f"Command {cmd[0]!r} did not return JSON: {e}") from e

    proc = subprocess.Popen(
      cmd,
      cwd=cwd,
      stdout=subprocess.PIPE,
      stderr=subprocess.STDOUT,
      text=True,
      env=run_env,
    )
    stdout = proc.stdout
    assert stdout is not None
    try:
      for line in iter(stdout.readline, ""):
        self._sink.write(line)
    finally:
      stdout.close()
      code = proc.wait()
    if code != 0:
      raise RuntimeError(f"Command {cmd[0]!r} exited with status {code}")
    return None


def _as_app_id(app: AppID | str | None) -> AppID | None:
  if not app:
    return None
  if isinstance(app, AppID):
    return app
  try:
    return AppID(app)
  except ValueError:
    return None


def _succeeded(exc: BaseException | None) -> bool:
  return exc is None or (isinstance(exc, SystemExit) and exc.code in (0, None))


def _describe(exc: BaseException) -> str:
  if isinstance(exc, ValueError | RuntimeError):
    return str(exc)
  if isinstance(exc, SystemExit):
    return f"exited with status {exc.code}"
  return f"{type(exc).__name__}: {exc}"


class ShellRecord:
  def __init__(
    self,
    ctx: KelsoCtx,
    app_id: AppID | None,
    args: dict[str, str],
    *,
    started_by: str,
  ):
    self.ctx = ctx
    self.app_id = app_id
    self.started_by = started_by
    self.started = datetime.now(UTC)
    self.log = begin_run(ctx, "shell", args, app_id=app_id, started=self.started)

  def close(self, ending: str, *, ok: bool = True) -> None:
    with open(self.ctx.config.activity_root / self.log, "a", encoding="utf-8") as f:
      f.write(f"Session {ending}\n")
    finish_run(
      self.ctx,
      self.log,
      "shell",
      app_id=self.app_id,
      status=OK if ok else ERROR,
      started=self.started,
      finished=datetime.now(UTC),
      started_by=self.started_by,
    )
