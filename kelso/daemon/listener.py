"""kelsod's listener: a call arrives over a socket or over HTTPS, becomes one
KelsodRequest, passes one access check and reaches one handler. The transports
own their wires; what a call means belongs to its handler.
"""

import asyncio
import json
import logging
import socket
import traceback
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from kelso.lib.kelsod_access import CALLER, CALLER_FORMS, Realm

logger = logging.getLogger("kelsod.listener")

MAX_REQUEST_BYTES = 1 << 20

# Calls one connection may have in flight before kelsod stops reading from it.
MAX_IN_FLIGHT = 64

WORKERS = 32

FAILED = "kelsod failed to answer; `journalctl -u kelsod` says why"


class Refused(ValueError):
  pass


@dataclass(frozen=True)
class KelsodRequest:
  do: str
  realm: Realm
  caller: str
  args: dict[str, Any]
  id: int | None = None

  @classmethod
  def parse(cls, message: Any) -> "KelsodRequest":
    if not isinstance(message, dict):
      raise ValueError("A request is one JSON object")
    do = message.get("do")
    realm, _, verb = do.partition(".") if isinstance(do, str) else ("", "", "")
    if realm not in Realm or not verb:
      raise ValueError(
        f"do is <realm>.<request>, such as sign_in.apps; got {do!r}. The realms "
        "are " + ", ".join(Realm)
      )
    caller = message.get("caller")
    if not isinstance(caller, str) or not CALLER.fullmatch(caller):
      raise ValueError(f"caller says who is asking: {CALLER_FORMS}; got {caller!r}")
    args = message.get("args", {})
    if not isinstance(args, dict):
      raise ValueError("args is a JSON object")
    id = message.get("id")
    if id is not None and (not isinstance(id, int) or isinstance(id, bool)):
      raise ValueError("id is a whole number")
    return cls(do, Realm(realm), caller, args, id)


Handler = Callable[[KelsodRequest], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Call:
  handler: Handler
  # Changes nothing, so HTTPS also answers it to a GET.
  reads: bool = False


class Dispatcher:
  def __init__(self, calls: Mapping[str, Call]):
    self.calls = dict(calls)

  def find(self, request: KelsodRequest, granted: Realm) -> Call:
    if not granted.grants(request.realm):
      raise Refused(
        f"{request.do} is in the {request.realm} realm, which this "
        f"{granted} access does not reach"
      )
    call = self.calls.get(request.do)
    if call is None:
      raise ValueError(f"kelso does not know the request {request.do!r}")
    return call

  async def answer(self, message: Any, granted: Realm) -> tuple[int, dict[str, Any]]:
    return await settle(self._answer(message, granted))

  async def _answer(self, message: Any, granted: Realm) -> dict[str, Any]:
    request = KelsodRequest.parse(message)
    return await self.find(request, granted).handler(request)


async def settle(answering: Awaitable[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
  """The HTTP status and the answer, which is sure to encode as JSON."""
  try:
    try:
      answer = {"result": await answering}
    except (ValueError, RuntimeError) as e:
      return 400, {"error": str(e)}
    json.dumps(answer)
    return 200, answer
  except Exception as e:
    _log_failure(e)
    return 500, {"error": FAILED}


def _log_failure(e: Exception) -> None:
  # A request or result may hold secrets, as may an exception's message: log
  # the exception's type and where it was raised, never what it says.
  logger.error(
    "a request failed with %s:\n%s",
    type(e).__name__,
    "".join(traceback.format_tb(e.__traceback__)),
  )


def _line(answer: dict[str, Any]) -> bytes:
  return json.dumps(answer, separators=(",", ":")).encode() + b"\n"


class SocketWire:
  def __init__(self, dispatcher: Dispatcher, granted: Realm):
    self._dispatcher = dispatcher
    self._granted = granted

  async def serve(self, sock: socket.socket) -> asyncio.Server:
    return await asyncio.start_server(
      self._connection, sock=sock, limit=MAX_REQUEST_BYTES
    )

  async def _connection(
    self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
  ) -> None:
    in_flight = asyncio.Semaphore(MAX_IN_FLIGHT)

    async def reply(answer: dict[str, Any]) -> None:
      try:
        writer.write(_line(answer))
        await writer.drain()
      except ConnectionError:
        pass

    async def call(message: Any) -> None:
      try:
        _, answer = await self._dispatcher.answer(message, self._granted)
        await reply({"id": message["id"], **answer})
      except Exception as e:
        _log_failure(e)
      finally:
        in_flight.release()

    try:
      async with asyncio.TaskGroup() as calls:
        while True:
          try:
            line = await reader.readline()
          except ValueError:
            await reply(
              {"id": None, "error": f"A request is at most {MAX_REQUEST_BYTES} bytes"}
            )
            return
          except ConnectionError:
            return
          if not line:
            return
          try:
            message = json.loads(line)
          except ValueError:
            message = None
          if not isinstance(message, dict):
            await reply(
              {"id": None, "error": "A request is one JSON object on one line"}
            )
          elif "id" in message:
            await in_flight.acquire()
            calls.create_task(call(message))
    finally:
      writer.close()


# Runs on the listener's loop until the event is set, then finishes.
Service = Callable[[asyncio.Event], Awaitable[None]]


class Listener:
  def __init__(self, calls: Mapping[str, Call]):
    self.dispatcher = Dispatcher(calls)
    self._loop = asyncio.new_event_loop()
    self._stop = asyncio.Event()
    self._sockets: list[tuple[socket.socket, Realm]] = []
    self._services: list[Service] = []

  def listen(self, sock: socket.socket, granted: Realm) -> None:
    self._sockets.append((sock, granted))

  def also_run(self, service: "Service") -> None:
    self._services.append(service)

  def run(self) -> None:
    workers = ThreadPoolExecutor(WORKERS, thread_name_prefix="kelsod-worker")
    self._loop.set_default_executor(workers)
    try:
      self._loop.run_until_complete(self._serve())
    finally:
      workers.shutdown(wait=False, cancel_futures=True)
      self._loop.close()

  def stop(self) -> None:
    self._loop.call_soon_threadsafe(self._stop.set)

  async def _serve(self) -> None:
    servers = [
      await SocketWire(self.dispatcher, granted).serve(sock)
      for sock, granted in self._sockets
    ]
    services = [self._loop.create_task(run(self._stop)) for run in self._services]
    for service in services:
      service.add_done_callback(_report_failure)
    await self._stop.wait()
    for server in servers:
      server.close()
    await asyncio.gather(*services, return_exceptions=True)
    still_open = asyncio.all_tasks() - {asyncio.current_task()}
    for task in still_open:
      task.cancel()
    await asyncio.gather(*still_open, return_exceptions=True)


def _report_failure(service: asyncio.Task) -> None:
  if not service.cancelled() and service.exception() is not None:
    logger.error("a kelsod service failed", exc_info=service.exception())
