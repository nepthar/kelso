"""What kelsod serves an app with a `kelso.app` connection.

The API for an ordinary app, kept apart from the admin API: recorded metrics
and apps' icons, to read.
"""

from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from kelso import VERSION
from kelso.lib import views
from kelso.lib.apps import AppID
from kelso.lib.icon import app_icon
from kelso.lib.kelso import KelsoCtx

# What an app sends may not run in kelsod's origin, which on TCP is the admin API.
ICON_HEADERS = {
  "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
  "X-Content-Type-Options": "nosniff",
}


def icon_response(app_id: str, ctx: KelsoCtx) -> Response:
  """The app's icon, or 404. Also served on the admin API."""
  try:
    found = app_icon(AppID(app_id), ctx)
  except ValueError:
    found = None
  if found is None:
    raise HTTPException(404, f"No icon for {app_id!r}")
  kind, body = found
  return Response(body, media_type=kind, headers=ICON_HEADERS)


def create_app_api(ctx_factory: Callable[[], KelsoCtx]) -> FastAPI:
  app = FastAPI(
    title="Kelso app API",
    version=VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
  )

  @app.exception_handler(StarletteHTTPException)
  def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

  @app.get("/metrics")
  def get_metrics(prefix: str = "", hours: int = 1) -> dict:
    if hours < 1:
      raise HTTPException(400, "hours must be >= 1")
    try:
      return views.metrics_view(ctx_factory(), prefix, hours)
    except ValueError as e:
      raise HTTPException(400, str(e)) from e

  @app.get("/apps/{app_id}/icon")
  def get_icon(app_id: str) -> Response:
    return icon_response(app_id, ctx_factory())

  return app
