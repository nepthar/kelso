"""What kelsod serves an app with a `kelso.app` connection.

The API for an ordinary app, kept apart from the admin API. Reading metrics
is all it does so far.
"""

from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from kelso import VERSION
from kelso.lib import views
from kelso.lib.kelso import KelsoCtx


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

  return app
