"""The route management JSON API (/api/routes).

The admin app's guard authenticates every /api/ request before it is routed
and leaves the token's name in `request.state.made_by`.
"""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import apps


class RoutePayload(BaseModel):
  app: str
  domain: str
  address: str
  port: int
  scheme: str = "http"
  sign_in: dict | None = None


def build_api_router(gw) -> APIRouter:
  """The `/api` router bound to `gw`, for an app whose guard sets `made_by`."""
  store = gw.store
  routes = gw.routes
  kelsod = gw.kelsod
  cfg = gw.config
  router = APIRouter(prefix="/api")

  def _token_refusal(who: str, body: RoutePayload) -> str | None:
    """Why a token may not put this route, or None.

    A token sets `sign_in` only with an address, where its sign-ins are then
    asked for: otherwise this host's kelsod would hand its own app's sign-in to
    the token's route.
    """
    if "@" in body.app:
      return "An app id cannot hold @."
    if body.sign_in and not store.token_address(who):
      return "A token sets sign_in only when it has a kelso host's address."
    if body.app.startswith(apps.OWN):
      return f"{apps.OWN}… app ids are for routes added on the admin page."
    return None

  @router.get("/routes")
  async def api_list_routes(request: Request):
    who = request.state.made_by
    # A caller sees its own apps by the ids it sent, and others' as this gateway
    # names them.
    mine = "@" + who
    return {
      "domain": cfg.domain,
      "auth_subdomain": cfg.auth_label,
      "routes": [
        dict(row) | {"app": row["app"].removesuffix(mine)} for row in store.routes()
      ],
    }

  @router.put("/routes/{subdomain}")
  async def api_put_route(request: Request, subdomain: str, body: RoutePayload):
    who = request.state.made_by
    sub = subdomain.strip().lower()
    dom = body.domain.strip().lower()
    if dom != cfg.domain:
      return JSONResponse(
        {"error": f"This gateway serves {cfg.domain!r}, not {dom!r}"},
        status_code=400,
      )
    if sub == cfg.auth_label:
      return JSONResponse(
        {
          "error": f"{sub}.{dom} is reserved for the sign-in host",
          "host": f"{sub}.{dom}",
          "owner": "net.klso.kelso-gw",
        },
        status_code=409,
      )
    open_paths = (body.sign_in or {}).get("open_paths", [])
    if not isinstance(open_paths, list) or not all(map(apps.open_path_ok, open_paths)):
      return JSONResponse(
        {"error": "sign_in.open_paths must be paths such as /api/, and not / alone"},
        status_code=400,
      )
    if reason := _token_refusal(who, body):
      return JSONResponse({"error": reason}, status_code=403)
    # The token's name is in the app's key, so a token replaces only its own routes.
    app = routes.app_key(body.app, who)
    existing = store.route(sub)
    if existing and existing["app"] != app:
      return JSONResponse(
        {
          "error": f"{sub}.{dom} is owned by {existing['app']}",
          "host": f"{sub}.{dom}",
          "owner": existing["app"],
        },
        status_code=409,
      )
    store.put_route(
      sub,
      app,
      dom,
      body.address,
      body.port,
      body.scheme,
      body.sign_in,
      made_by=who,
    )
    kelsod.clear_cache(app)
    gw.write_traefik()
    return {"ok": True}

  @router.delete("/routes/{subdomain}")
  async def api_delete_route(request: Request, subdomain: str):
    who = request.state.made_by
    sub = subdomain.strip().lower()
    existing = store.route(sub)
    if existing and existing["made_by"] != who:
      return JSONResponse(
        {"error": f"{sub} was made by {existing['made_by']}, not {who}."},
        status_code=403,
      )
    store.delete_route(sub)
    if existing:
      kelsod.clear_cache(existing["app"])
    gw.write_traefik()
    return {"ok": True}

  return router
