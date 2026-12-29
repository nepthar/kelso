from __future__ import annotations

import io
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import TextIO

from kelso.lib.activity import (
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

DETACH_NOTE = "\n[kelso] detaching from running activity after 5 minutes\n"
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
    self._stack = ExitStack()
    logs = (
      self._sink if self.echo_logs else self._stack.enter_context(_Sink(self._file))
    )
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
    status = _status(exc)
    detached = status == DETACHED
    if status != ERROR:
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
          status=status,
          args=self.args,
          started=self._started,
          finished=datetime.now(UTC),
          started_by=self.started_by,
        )
      except Exception:  # noqa: BLE001 - a log failure must not hide the block's own error
        logger.exception("could not record activity for `%s`", self.verb)
    return detached


def _as_app_id(app: AppID | str | None) -> AppID | None:
  if not app:
    return None
  match app:
    case AppID():
      return app
  try:
    return AppID(app)
  except ValueError:
    return None


def _status(exc: BaseException | None) -> str:
  match exc:
    case Detached():
      return DETACHED
    case None | SystemExit(code=0 | None):
      return OK
    case _:
      return ERROR


def _describe(exc: BaseException) -> str:
  match exc:
    case ValueError() | RuntimeError():
      return str(exc)
    case SystemExit(code=code):
      return f"exited with status {code}"
    case _:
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
