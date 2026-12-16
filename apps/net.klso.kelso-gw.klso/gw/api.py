"""The admin app's guard authenticates every /api/ request before it is routed
and leaves the token's name in `request.state.made_by`.
"""

from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

import apps


class CheckPayload(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str
  headers: list[str] = []
  query: list[str] = []


class SignInPayload(BaseModel):
  model_config = ConfigDict(extra="forbid")

  level: Literal["header", "session"] | None = None
  header_names: list[str] = []
  accounts: list[str] = []
  open_paths: list[str] = []
  login_paths: list[str] = []
  check: CheckPayload | None = None


class RoutePayload(BaseModel):
  app: str
  name: str = "main"
  domain: str
  address: str
  port: int
  scheme: Literal["http", "https"] = "http"
  sign_in: SignInPayload | None = None


# A frontend that is restarting gets the route within seconds of answering
# again, so kelso's start of an app does not fail over it.
async def _pushed(gw):
  if (problem := await gw.push()) and not gw.frontend.undelivered:
    return JSONResponse({"error": problem}, status_code=502)
  return {"ok": True}


def build_api_router(gw) -> APIRouter:
  store = gw.store
  routes = gw.routes
  kelsod = gw.kelsod
  cfg = gw.config
  router = APIRouter(prefix="/api")

  # A token sets `sign_in` only with an address: otherwise this host's kelsod
  # would hand its own app's sign-in to the token's route.
  def _token_refusal(who: str, body: RoutePayload) -> str | None:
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
    # A caller sees its own apps by the ids it sent, others' by this gateway's.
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
    if not apps.SUBDOMAIN.fullmatch(sub) or len(f"{sub}.{dom}") > 253:
      return JSONResponse(
        {
          "error": f"{sub}.{dom} is not a host name: use lower-case letters, "
          "digits and -, with no - at the start or end of a part and at most "
          "63 characters a part"
        },
        status_code=400,
      )
    if sub == cfg.auth_label or store.is_connector(sub):
      what = "the sign-in host" if sub == cfg.auth_label else "a web gateway"
      return JSONResponse(
        {
          "error": f"{sub}.{dom} is reserved for {what}",
          "host": f"{sub}.{dom}",
          "owner": "net.klso.kelso-gw",
        },
        status_code=409,
      )
    if reason := _token_refusal(who, body):
      return JSONResponse({"error": reason}, status_code=403)
    check = body.sign_in.check if body.sign_in else None
    for key in ("open_paths", "login_paths"):
      paths = getattr(body.sign_in, key, [])
      if not all(map(apps.open_path_ok, paths)):
        return JSONResponse(
          {
            "error": f"sign_in.{key} must be paths such as /api/ or "
            "/items/*/images, not / alone, "
            "in lower-case letters, digits, -, ., _ and ~, as paths are matched "
            "in lower case"
          },
          status_code=400,
        )
    sent = body.sign_in.header_names if body.sign_in else []
    if problem := next(filter(None, map(apps.take_problem, sent)), ""):
      return JSONResponse(
        {"error": f"sign_in.header_names: {problem}"}, status_code=400
      )
    if check and not apps.check_ok(check.path, check.headers, check.query, sent):
      return JSONResponse(
        {
          "error": "sign_in.check needs a path starting with one /, with no # "
          "or spaces, and headers or query: the names a client's token arrives "
          "under, never Cookie, Host or a header the gateway sends"
        },
        status_code=400,
      )
    # The token's name in the key stops a token replacing others' routes.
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
      body.sign_in.model_dump() if body.sign_in else None,
      made_by=who,
      name=body.name,
    )
    kelsod.clear_cache(app)
    return await _pushed(gw)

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
    return await _pushed(gw)

  return router
