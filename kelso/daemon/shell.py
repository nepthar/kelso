import asyncio
import fcntl
import ipaddress
import json
import logging
import os
import signal
import struct
import subprocess
import sys
import termios
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from starlette.websockets import WebSocket

from kelso.action import ShellRecord
from kelso.lib.docker import DOCKER, docker_run_command
from kelso.lib.kelso import KelsoCtx
from kelso.lib.shell import PID_MARKER, ShellCommand, hangup_args, host_shell

logger = logging.getLogger("kelsod.shell")

IDLE_SECONDS = 15 * 60

EXITED = 1000
IDLE = 4000
REFUSED = 4001

# Not preexec_fn: it is unsafe in a threaded process. Reset SIGHUP in case
# the parent ignored it, so closing the PTY master hangs up the child.
_CTTY = """\
import fcntl, os, signal, sys, termios
signal.signal(signal.SIGHUP, signal.SIG_DFL)
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
try:
    os.execvp(sys.argv[1], sys.argv[1:])
except OSError as e:
    sys.exit(f"{sys.argv[1]}: {e.strerror}")
"""


def shell_argv(cmd: ShellCommand) -> list[str]:
  return [DOCKER, *cmd.docker_args]


def hang_up(cmd: ShellCommand, pid: int) -> None:
  code = docker_run_command(
    hangup_args(cmd, pid), cwd=cmd.cwd, json_output=False, check=False, env=cmd.env
  ).returncode
  if code:
    logger.warning("could not hang up shell %d in %s (%d)", pid, cmd.app_id, code)


def network_refusal(ws: WebSocket) -> str | None:
  # The API has no auth: refuse network shells whatever [kelsod] host says.
  server = ws.scope.get("server")
  if server and server[1] is None:
    return None  # The admin socket: uvicorn gives its path and no port.
  try:
    if server and ipaddress.ip_address(server[0]).is_loopback:
      return None
  except ValueError:
    pass
  return "Shells open only over kelsod's admin socket or loopback."


async def refuse(ws: WebSocket, message: str) -> None:
  await ws.accept()
  await ws.send_bytes(message.replace("\n", "\r\n").encode() + b"\r\n")
  # A close reason is capped at 123 bytes.
  await ws.close(REFUSED, message.encode()[:120].decode(errors="ignore"))


async def serve(
  ws: WebSocket, cmd: ShellCommand, ctx: KelsoCtx, *, started_by: str
) -> None:
  record = await asyncio.to_thread(
    lambda: ShellRecord(ctx, cmd.app_id, {"unit": cmd.unit}, started_by=started_by)
  )
  await _session(
    ws,
    record,
    shell_argv(cmd),
    cwd=cmd.cwd,
    env=cmd.env,
    hangup=lambda pid: hang_up(cmd, pid),
  )


async def serve_host(ws: WebSocket, ctx: KelsoCtx, *, started_by: str) -> None:
  argv, home = host_shell()
  record = await asyncio.to_thread(
    lambda: ShellRecord(ctx, None, {"shell": argv[0]}, started_by=started_by)
  )
  # Nothing else sets TERM here: docker does it for a container's shell.
  env = {"TERM": "xterm-256color"}
  await _session(ws, record, argv, cwd=home, env=env, hangup=None)


async def _session(
  ws: WebSocket,
  record: ShellRecord,
  argv: list[str],
  *,
  cwd: Path,
  env: dict[str, str],
  hangup: Callable[[int], None] | None,
) -> None:
  ending = _Ending()
  try:
    await ws.accept()
    await _relay(ws, argv, cwd=cwd, env=env, hangup=hangup, ending=ending)
  finally:
    await _finish(partial(record.close, ending.text, ok=ending.ok))


# Set before closing: a cancelled handler loses its return value.
@dataclass
class _Ending:
  text: str = "disconnected"
  ok: bool = True


def _set_size(fd: int, cols: int, rows: int) -> None:
  fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _end(
  proc: subprocess.Popen,
  master: int,
  pid: int | None,
  hangup: Callable[[int], None] | None,
) -> None:
  running = proc.poll() is None
  # Closing our end is the terminal hanging up: the kernel sends the session
  # SIGHUP. It goes first because a shell exiting from a terminal waits for its
  # output to drain, which nothing would read.
  os.close(master)
  if not running:
    return
  try:
    proc.wait(5)
  except subprocess.TimeoutExpired:
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
  if pid is not None and hangup is not None:
    hangup(pid)


async def _finish(call: Callable[[], None]) -> None:
  # Not to_thread: that is a task, which kelsod stopping cancels along with the
  # handler, and a call no thread had picked up yet would never run.
  await asyncio.shield(asyncio.get_running_loop().run_in_executor(None, call))


async def _ready(add, remove, fd: int) -> None:
  loop = asyncio.get_running_loop()
  ready = loop.create_future()
  add(fd, lambda: ready.done() or ready.set_result(None))
  try:
    await ready
  finally:
    remove(fd)


async def _relay(
  ws: WebSocket,
  argv: list[str],
  *,
  cwd: Path,
  env: dict[str, str],
  hangup: Callable[[int], None] | None,
  ending: _Ending,
) -> None:
  loop = asyncio.get_running_loop()
  master, slave = os.openpty()
  _set_size(master, 80, 24)
  proc = subprocess.Popen(
    [sys.executable, "-c", _CTTY, *argv],
    cwd=cwd,
    env={**os.environ, **env},
    stdin=slave,
    stdout=slave,
    stderr=slave,
    start_new_session=True,
  )
  os.close(slave)
  os.set_blocking(master, False)
  last = time.monotonic()
  pid = None

  async def read() -> bytes:
    while True:
      try:
        return os.read(master, 65536)
      except BlockingIOError:
        await _ready(loop.add_reader, loop.remove_reader, master)
      except OSError:
        # EIO on Linux once every copy of the child's side is closed.
        return b""

  async def write(data: bytes) -> None:
    while data:
      try:
        data = data[os.write(master, data) :]
      except BlockingIOError:
        await _ready(loop.add_writer, loop.remove_writer, master)

  async def output() -> None:
    nonlocal last, pid
    while data := await read():
      last = time.monotonic()
      if pid is None and (found := PID_MARKER.search(data)):
        pid = int(found.group(1))
        data = data[: found.start()] + data[found.end() :]
      if data:
        await ws.send_bytes(data)

  async def keys() -> None:
    nonlocal last
    while True:
      message = await ws.receive()
      if message["type"] == "websocket.disconnect":
        return
      last = time.monotonic()
      if message.get("bytes"):
        await write(message["bytes"])
      elif message.get("text"):
        size = json.loads(message["text"]).get("resize")
        if size:
          _set_size(master, int(size[0]), int(size[1]))

  async def idle() -> None:
    while (left := last + IDLE_SECONDS - time.monotonic()) > 0:
      await asyncio.sleep(left)

  out = asyncio.create_task(output())
  tasks = {out, asyncio.create_task(keys()), idle_task := asyncio.create_task(idle())}
  try:
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
      task.cancel()
    # Before the fd closes, so no cancelled wait unregisters a reused number.
    await asyncio.gather(*tasks, return_exceptions=True)
    if out in done and out.exception() is None:
      code = await asyncio.to_thread(proc.wait)
      ending.text, ending.ok = f"exited {code}", code == 0
      await ws.close(EXITED, ending.text)
    elif idle_task in done:
      minutes = round(IDLE_SECONDS / 60)
      ending.text = f"closed after {minutes} minutes idle"
      await ws.send_bytes(f"\r\n[closed after {minutes} minutes idle]\r\n".encode())
      await ws.close(IDLE, "idle")
  finally:
    for task in tasks:
      task.cancel()
    # One blocking call: a cancelled handler re-raises at every await.
    await _finish(partial(_end, proc, master, pid, hangup))
