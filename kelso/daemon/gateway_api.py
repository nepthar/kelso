"""What kelsod serves a gateway app, on its own socket: sign-in values, nothing else.

Kept apart from the admin API so the app most exposed to the internet never
holds the admin socket.
"""

from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from kelso import VERSION
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import load_run_data, loaded_routes


def _on_a_gateway(app: AppID, ctx: KelsoCtx) -> bool:
  providers = ctx.config.route_providers
  return any(
    tag in providers and providers[tag].kind == "gateway"
    for route in loaded_routes(app, ctx).values()
    for tag in route.providers
  )


def create_gateway_app(ctx_factory: Callable[[], KelsoCtx]) -> FastAPI:
  app = FastAPI(title="Kelso gateway API", version=VERSION)

  @app.exception_handler(StarletteHTTPException)
  def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

  @app.get("/sign-in/{app_id}/secrets")
  def sign_in_secrets(app_id: str) -> dict:
    """The value of each config the app's `[sign_in]` references."""
    ctx = ctx_factory()
    try:
      resolved = AppID(app_id)
      spec = ctx.loaded_spec(resolved)
    except ValueError as e:
      raise HTTPException(404, str(e)) from None
    if spec is None:
      raise HTTPException(404, f"No loaded app {app_id!r}")
    try:
      routed = _on_a_gateway(resolved, ctx)
    except TypeError:
      routed = False
    if spec.sign_in is None or not routed:
      raise HTTPException(
        403,
        f"{resolved} must declare [sign_in] and have a route on a gateway "
        "route provider",
      )
    values = load_run_data(spec, ctx).config_values
    return {
      "values": {name: values[name].value or "" for name in spec.sign_in.config_refs}
    }

  return app
