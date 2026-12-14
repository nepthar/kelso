"""kelsod's hot path: requests that stand between a visitor and an app. One JSON
object on a line each way, on a connection that may stay open. Owns the wire
and the dispatch on `do`; what a request means belongs to its handler.
"""

import asyncio
import json
import logging
import socket
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

logger = logging.getLogger("kelsod.hot_path")

Handler = Callable[[dict[str, Any]], dict[str, Any]]

MAX_REQUEST_BYTES = 1 << 20

# A handler may wait on a container or another host for many seconds.
WORKERS = 32


class HotPath:
  def __init__(self, handlers: Mapping[str, Handler]):
    self._handlers = dict(handlers)
    self._loop = asyncio.new_event_loop()
    self._stop = asyncio.Event()
    self._workers = ThreadPoolExecutor(WORKERS, thread_name_prefix="kelsod-hot")

  def answer(self, line: bytes) -> bytes:
    try:
      result = self._dispatch(line)
    except (ValueError, RuntimeError) as e:
      result = {"error": str(e)}
    except Exception:
      # A request or result may hold secrets: log the traceback, never either.
      logger.exception("a hot path request failed")
      result = {"error": "kelsod failed to answer; `journalctl -u kelsod` says why"}
    return json.dumps(result, separators=(",", ":")).encode() + b"\n"

  def _dispatch(self, line: bytes) -> dict[str, Any]:
    try:
      request = json.loads(line)
    except ValueError:
      request = None
    if not isinstance(request, dict):
      raise ValueError("A request is one JSON object on one line")
    do = request.get("do")
    handler = self._handlers.get(do) if isinstance(do, str) else None
    if handler is None:
      raise ValueError(f"kelso does not know the request {do!r}")
    return handler(request)

  def run(self, sockets: list[socket.socket]) -> None:
    try:
      self._loop.run_until_complete(self._serve(sockets))
    finally:
      self._workers.shutdown(wait=False, cancel_futures=True)
      self._loop.close()

  def stop(self) -> None:
    self._loop.call_soon_threadsafe(self._stop.set)

  async def _serve(self, sockets: list[socket.socket]) -> None:
    servers = [
      await asyncio.start_server(self._connection, sock=sock, limit=MAX_REQUEST_BYTES)
      for sock in sockets
    ]
    await self._stop.wait()
    for server in servers:
      server.close()
    open_connections = asyncio.all_tasks() - {asyncio.current_task()}
    for task in open_connections:
      task.cancel()
    await asyncio.gather(*open_connections, return_exceptions=True)

  async def _connection(
    self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
  ) -> None:
    try:
      while True:
        try:
          line = await reader.readline()
        except ValueError:
          writer.write(
            b'{"error":"A request is at most %d bytes"}\n' % MAX_REQUEST_BYTES
          )
          await writer.drain()
          return
        if not line:
          return
        writer.write(await self._loop.run_in_executor(self._workers, self.answer, line))
        await writer.drain()
    except ConnectionError:
      pass
    finally:
      writer.close()
