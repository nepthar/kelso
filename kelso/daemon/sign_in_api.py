"""Kept apart from the admin API so the app most exposed to the internet, a
gateway, never holds the admin socket.
"""

from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from kelso import VERSION
from kelso.daemon import load_context
from kelso.daemon.sign_in import HostAddress, answer, ask_host

sign_in_api = FastAPI(title="Kelso sign-in API", version=VERSION)


@sign_in_api.exception_handler(StarletteHTTPException)
def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
  return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


@sign_in_api.post("/sign-in")
def ask(request: dict[str, Any]) -> dict:
  try:
    if "host" not in request:
      return answer(request, load_context())
    address = HostAddress(request.pop("host"), request.pop("user", None))
    return ask_host(address, request)
  except ValueError as e:
    raise HTTPException(400, str(e)) from None
  except RuntimeError as e:
    raise HTTPException(502, str(e)) from None
