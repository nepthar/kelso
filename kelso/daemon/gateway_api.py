"""What kelsod serves a gateway app, on its own socket: starting app sign-ins.

Kept apart from the admin API so the app most exposed to the internet never
holds the admin socket.
"""

from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from kelso import VERSION
from kelso.lib.apps import AppID
from kelso.lib.gateways import PROVIDERS
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import loaded_routes
from kelso.lib.sign_in import sign_in_headers


class StartSignInRequest(BaseModel):
  account: str


def _on_sign_in_provider(app: AppID, ctx: KelsoCtx) -> bool:
  providers = ctx.config.gateway_providers
  return any(
    tag in providers
    and (cls := PROVIDERS.get(providers[tag].kind)) is not None
    and cls.SUPPORTS_SIGN_IN
    for route in loaded_routes(app, ctx).values()
    for tag in route.providers
  )


def create_gateway_app(ctx_factory: Callable[[], KelsoCtx]) -> FastAPI:
  app = FastAPI(title="Kelso gateway API", version=VERSION)

  @app.exception_handler(StarletteHTTPException)
  def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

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
    try:
      routed = _on_sign_in_provider(resolved, ctx)
    except TypeError:
      routed = False
    if spec.sign_in is None or not routed:
      raise HTTPException(
        403,
        f"{resolved} must declare [sign_in] and have a route on a gateway "
        "provider that supports sign-in",
      )
    try:
      headers = sign_in_headers(
        spec, ctx.app_store(resolved), body.account, hide_secrets=False
      )
    except ValueError as e:
      raise HTTPException(400, str(e)) from None
    return {
      "headers": headers,
      "entry_path": spec.sign_in.entry_path or "",
    }

  return app
