"""Kept apart from the admin API so the app most exposed to the internet, a
gateway, never holds the admin socket.
"""

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from kelso import VERSION
from kelso.daemon.sign_in import HostAddress, answer, ask_host
from kelso.lib.kelso import KelsoCtx


def create_sign_in_app(ctx_factory: Callable[[], KelsoCtx]) -> FastAPI:
  app = FastAPI(title="Kelso sign-in API", version=VERSION)

  @app.exception_handler(StarletteHTTPException)
  def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

  @app.post("/sign-in")
  def ask(request: dict[str, Any]) -> dict:
    try:
      if "host" not in request:
        return answer(request, ctx_factory())
      address = HostAddress(request.pop("host"), request.pop("user", None))
    except ValueError as e:
      raise HTTPException(400, str(e)) from None
    except RuntimeError as e:
      raise HTTPException(502, str(e)) from None
    try:
      return ask_host(address, request)
    except RuntimeError as e:
      raise HTTPException(502, str(e)) from None

  return app
