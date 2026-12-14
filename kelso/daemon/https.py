"""kelsod's HTTPS wire: a call's name is the path, an access token proves the
realm, and a GET is answered only for a call that changes nothing.
"""

import asyncio
import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import uvicorn

from kelso.daemon.listener import (
  MAX_REQUEST_BYTES,
  Dispatcher,
  KelsodRequest,
  Refused,
  Service,
  settle,
)
from kelso.lib.kelsod_access import Grant

NO_TOKEN = (
  "This needs an access token, sent as `Authorization: Bearer <token>`. "
  "`kelso access new <realm> <caller>` on the kelso host makes one"
)


class HttpsWire:
  def __init__(self, dispatcher: Dispatcher, check: Callable[[str], Grant | None]):
    self._dispatcher = dispatcher
    self._check = check

  async def __call__(self, scope, receive, send) -> None:
    if scope["type"] != "http":
      return
    status, answer = await self._answer(scope, receive)
    body = json.dumps(answer, separators=(",", ":")).encode()
    headers = [(b"content-type", b"application/json")]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})

  async def _answer(self, scope, receive) -> tuple[int, dict[str, Any]]:
    authorization = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
    scheme, _, token = authorization.partition(" ")
    grant = None
    if scheme.lower() == "bearer":
      grant = await asyncio.to_thread(self._check, token.strip())
    if grant is None:
      return 401, {"error": NO_TOKEN}

    method = scope["method"]
    if method == "GET":
      args = dict(parse_qsl(scope["query_string"].decode("latin-1")))
      message: Any = {"caller": args.pop("caller", grant.caller), "args": args}
    elif method == "POST":
      body = await _body(receive)
      if body is None:
        return 413, {"error": f"A request is at most {MAX_REQUEST_BYTES} bytes"}
      try:
        message = json.loads(body) if body else {}
      except ValueError:
        message = None
      if not isinstance(message, dict):
        return 400, {"error": "A request's body is one JSON object"}
      message.setdefault("caller", grant.caller)
    else:
      return 405, {"error": "kelsod answers GET and POST"}
    message["do"] = scope["path"].lstrip("/")

    try:
      request = KelsodRequest.parse(message)
      if request.caller != grant.caller:
        raise Refused(
          f"This access token was issued to {grant.caller}, not {request.caller}"
        )
      call = self._dispatcher.find(request, grant.realm)
    except Refused as e:
      return 403, {"error": str(e)}
    except ValueError as e:
      return 400, {"error": str(e)}
    if method == "GET" and not call.reads:
      return 405, {"error": f"{request.do} changes things: send it as a POST"}

    status, answer = await settle(call.handler(request))
    if request.id is not None:
      answer = {"id": request.id, **answer}
    return status, answer


async def _body(receive) -> bytes | None:
  body = b""
  while True:
    message = await receive()
    if message["type"] != "http.request":
      return None
    body += message.get("body", b"")
    if len(body) > MAX_REQUEST_BYTES:
      return None
    if not message.get("more_body"):
      return body


def https_service(
  wire: HttpsWire, sock: socket.socket, cert: Path, key: Path
) -> Service:
  async def run(stopping: asyncio.Event) -> None:
    server = uvicorn.Server(
      uvicorn.Config(
        wire,
        ssl_certfile=str(cert),
        ssl_keyfile=str(key),
        lifespan="off",
        log_config=None,
        access_log=False,
      )
    )
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    await stopping.wait()
    server.should_exit = True
    await serving

  return run
