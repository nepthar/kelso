"""What kelsod serves a gateway app, on its own socket: starting app sign-ins.

Kept apart from the admin API so the app most exposed to the internet never
holds the admin socket.
"""

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from kelso import VERSION
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.sign_in import (
  HostAddress,
  NoSignIn,
  answer,
  ask_host,
  on_sign_in_gateway,
  sign_in,
)


class StartSignInRequest(BaseModel):
  account: str


def create_sign_in_app(ctx_factory: Callable[[], KelsoCtx]) -> FastAPI:
  app = FastAPI(title="Kelso sign-in API", version=VERSION)

  @app.exception_handler(StarletteHTTPException)
  def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

  @app.post("/sign-in")
  def ask(request: dict[str, Any]) -> dict:
    """Answer one sign-in request, or send it on to the host it names."""
    try:
      if "host" not in request:
        return answer(request, ctx_factory())
      address = HostAddress(request.pop("host"), request.pop("user", None))
    except ValueError as e:
      raise HTTPException(400, str(e)) from None
    try:
      return ask_host(address, request)
    except RuntimeError as e:
      raise HTTPException(502, str(e)) from None

  @app.post("/sign-in/{app_id}/start")
  def start_sign_in(app_id: str, body: StartSignInRequest) -> dict:
    """Resolve what the gateway needs to sign one visitor in as `body.account`."""
    ctx = ctx_factory()
    try:
      resolved = AppID(app_id)
      spec = ctx.loaded_spec(resolved)
    except ValueError as e:
      raise HTTPException(404, str(e)) from None
    if spec is None:
      raise HTTPException(404, f"No loaded app {app_id!r}")
    if not on_sign_in_gateway(spec, ctx):
      raise HTTPException(
        403, f"{resolved} has no route on a gateway provider that signs visitors in"
      )
    try:
      result = sign_in(spec, body.account, ctx)
    except ValueError as e:
      raise HTTPException(400, str(e)) from None
    if isinstance(result, NoSignIn):
      raise HTTPException(403, result.reason)
    return {"headers": result.headers, "entry_path": result.entry_path or ""}

  return app
