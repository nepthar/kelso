"""The admin app's guard authenticates every /api/ request before it is routed,
checks its token's scope with `needs`, and leaves the token's name in
`request.state.made_by`. What needs ADMIN takes the admin's session, not a token.
"""

import logging
from typing import Literal

import grants
import rules
from db import Scope
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from policy import Grant, Level
from pydantic import BaseModel, ConfigDict

import apps

log = logging.getLogger("kelso-gw")

ADMIN = "admin"
SCOPES = {
  "routes": {"routes"},
  "look": {"look"},
  "rules": {"look", "rules"},
  "all": {"routes", "look", "rules"},
}


def needs(method: str, path: str) -> str:
  if path.startswith("/api/grants"):
    return ADMIN
  if path.startswith("/api/routes"):
    return "routes"
  if (
    method == "POST" and path.startswith("/api/rules") and not path.endswith("/preview")
  ):
    return "rules"
  return "look"


def refusal(e: Exception) -> JSONResponse:
  status = (
    404
    if isinstance(e, (rules.NotFound, LookupError))
    else 409
    if isinstance(e, rules.Conflict)
    else 400
    if isinstance(e, ValueError)
    else 502
  )
  return JSONResponse({"error": str(e)}, status_code=status)


class CheckPayload(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str
  headers: list[str] = []
  query: list[str] = []


class SignInPayload(BaseModel):
  model_config = ConfigDict(extra="forbid")

  kind: Literal["header", "session"] | None = None
  header_names: list[str] = []
  accounts: list[str] = []
  lists_accounts: bool = False
  open_paths: list[str] = []
  login_paths: list[str] = []
  check: CheckPayload | None = None


class GrantPayload(BaseModel):
  model_config = ConfigDict(extra="forbid")

  app: str
  host: str
  # A domain account. None is Anyone. An update keeps the grant's own.
  account: int | None = None
  scope: Scope
  level: Level
  app_account: str = ""

  def grant(self) -> Grant:
    name = self.app_account.strip() or None
    return Grant(self.app, self.host, self.account, self.scope, self.level, name)


def grant_json(g: Grant) -> dict:
  return g._asdict() | {"scope": g.scope.value, "level": g.level.value}


class PreviewPayload(BaseModel):
  model_config = ConfigDict(extra="forbid")

  when: dict
  show: rules.Show = "all"


class RulePayload(BaseModel):
  model_config = ConfigDict(extra="forbid")

  when: dict
  note: str = ""
  lasts: str = "1h"


class RoutePayload(BaseModel):
  app: str
  name: str = "main"
  desc: str = ""
  admin: bool | None = None
  domain: str
  address: str
  port: int
  scheme: Literal["http", "https"] = "http"
  sign_in: SignInPayload | None = None


def _sign_in_problem(sign_in: SignInPayload | None) -> str:
  if sign_in is None:
    return ""
  if sign_in.lists_accounts:
    if sign_in.kind is None:
      return "sign_in.lists_accounts requires sign_in.kind"
    if sign_in.accounts:
      return "sign_in cannot set both accounts and lists_accounts"
  for key in ("open_paths", "login_paths"):
    if not all(map(apps.open_path_ok, getattr(sign_in, key))):
      return (
        f"sign_in.{key} must be paths such as /api/ or /items/*/images, not / alone, "
        "in lower-case letters, digits, -, ., _ and ~, as paths are matched in lower case"
      )
  if problem := next(filter(None, map(apps.take_problem, sign_in.header_names)), ""):
    return f"sign_in.header_names: {problem}"
  if (check := sign_in.check) and not apps.check_ok(
    check.path, check.headers, check.query, sign_in.header_names
  ):
    return (
      "sign_in.check needs a path starting with one /, with no # or spaces, and "
      "headers or query: the names a client's token arrives under, never Cookie, "
      "Host or a header the gateway sends"
    )
  return ""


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
    if "@" in body.app or not body.app.strip():
      return "An app id cannot be empty or hold @."
    if (body.sign_in or body.admin is not None) and not store.token_address(who):
      return "Setting sign_in or admin requires a token with a kelso host's address."
    if body.app.startswith(apps.OWN):
      return f"{apps.OWN}… app ids are for routes added on the admin page."
    return None

  @router.get("/routes")
  async def api_list_routes(request: Request):
    who = request.state.made_by
    # A caller sees its own apps by the ids it sent, others' by this gateway's.
    mine = "@" + who
    return {
      "domains": sorted(store.domains),
      "sign_in_domain": store.sign_in_domain,
      "auth_subdomain": cfg.auth_label,
      "routes": [
        dict(row)
        | {
          "app": row["app"].removesuffix(mine),
          "subdomain": row["host"].removesuffix("." + row["domain"]),
        }
        for row in store.routes()
      ],
    }

  @router.put("/routes/{host}")
  async def api_put_route(request: Request, host: str, body: RoutePayload):
    who = request.state.made_by
    host = host.strip().lower()
    dom = body.domain.strip().lower()
    if dom not in store.domains:
      return JSONResponse(
        {
          "error": f"This gateway does not serve {dom!r}. Add it on the "
          "gateway's Settings page, under Domains."
        },
        status_code=400,
      )
    sub = host.removesuffix("." + dom)
    if sub == host or not apps.host_ok(sub, dom):
      return JSONResponse(
        {
          "error": f"{host} is not a host name under {dom}: use lower-case "
          "letters, digits and -, with no - at the start or end of a part and "
          "at most 63 characters a part"
        },
        status_code=400,
      )
    if (nearest := store.domain_of(host)) != dom:
      return JSONResponse(
        {
          "error": f"{host} is under {nearest}, another of this gateway's "
          "domains: register it with a provider for that domain."
        },
        status_code=400,
      )
    if dom != store.sign_in_domain:
      return JSONResponse(
        {
          "error": "Register on the sign-in domain. Secondary domains cannot serve routes yet."
        },
        status_code=400,
      )
    if what := gw.reserved(host):
      return JSONResponse(
        {
          "error": f"{host} is reserved for {what}",
          "host": host,
          "owner": "net.klso.kelso-gw",
        },
        status_code=409,
      )
    if problem := apps.upstream_problem(body.address, body.port):
      return JSONResponse({"error": problem}, status_code=400)
    if reason := _token_refusal(who, body):
      return JSONResponse({"error": reason}, status_code=403)
    if problem := _sign_in_problem(body.sign_in):
      return JSONResponse({"error": problem}, status_code=400)
    # The token's name in the key stops a token replacing others' routes.
    app = routes.app_key(body.app, who)
    existing = store.route(host)
    if existing and existing["app"] != app:
      return JSONResponse(
        {
          "error": f"{host} is owned by {existing['app']}",
          "host": host,
          "owner": existing["app"],
        },
        status_code=409,
      )
    store.put_route(
      host,
      app,
      dom,
      body.address,
      body.port,
      body.scheme,
      body.sign_in.model_dump() if body.sign_in else None,
      made_by=who,
      name=body.name,
      desc=body.desc,
      admin=body.admin,
    )
    kelsod.clear_cache(app)
    return await _pushed(gw)

  @router.delete("/routes/{host}")
  async def api_delete_route(request: Request, host: str):
    who = request.state.made_by
    host = host.strip().lower()
    existing = store.route(host)
    if existing and existing["made_by"] != who:
      return JSONResponse(
        {"error": f"{host} was made by {existing['made_by']}, not {who}."},
        status_code=403,
      )
    store.delete_route(host)
    if existing:
      kelsod.clear_cache(existing["app"])
    return await _pushed(gw)

  @router.get("/requests")
  async def api_requests(
    host: str = "",
    address: str = "",
    blocked: bool = False,
    limit: int = Query(100, ge=1, le=1000),
    show: rules.Show = "all",
  ):
    try:
      return await rules.requests(gw, host, address, blocked, limit, show)
    except (ValueError, RuntimeError) as e:
      return refusal(e)

  @router.get("/rules")
  async def api_rules():
    return {"rules": rules.listed(gw)}

  @router.post("/rules/preview")
  async def api_preview(body: PreviewPayload):
    try:
      return await rules.preview(gw, body.when, body.show)
    except (ValueError, RuntimeError) as e:
      return refusal(e)

  def _changed(rule, problem, status=200):
    return JSONResponse(rule | ({"problem": problem} if problem else {}), status)

  @router.post("/rules")
  async def api_add_rule(request: Request, body: RulePayload):
    who = request.state.made_by
    try:
      rule, problem = await rules.add(gw, body.when, body.note, body.lasts, who)
    except (ValueError, RuntimeError) as e:
      return refusal(e)
    return _changed(rule, problem, 201)

  @router.post("/rules/{rid}/end")
  async def api_end_rule(request: Request, rid: str):
    try:
      rule, problem = await rules.end(gw, rid, request.state.made_by)
    except (LookupError, rules.Conflict) as e:
      return refusal(e)
    return _changed(rule, problem)

  @router.get("/grants")
  async def api_grants():
    return {"grants": [grant_json(grants.from_row(row)) for row in store.grants()]}

  async def _granted(request, did: str, g: Grant, status=200, push=True):
    log.info(
      "%s %s grant=%s level=%s scope=%s account=%s host=%s app=%s",
      request.state.made_by,
      did,
      g.id,
      g.level.value,
      g.scope.value,
      "anyone" if g.account is None else g.account,
      g.host,
      g.app,
    )
    return _changed(grant_json(g), await gw.push() if push else None, status)

  @router.post("/grants")
  async def api_create_grant(request: Request, body: GrantPayload):
    try:
      g = gw.policy.create(body.grant())
    except ValueError as e:
      return refusal(e)
    return await _granted(request, "created", g, 201)

  @router.put("/grants/{gid}")
  async def api_update_grant(request: Request, gid: int, body: GrantPayload):
    try:
      g = gw.policy.update(gid, body.grant())
    except (LookupError, ValueError) as e:
      return refusal(e)
    return await _granted(request, "updated", g)

  @router.delete("/grants/{gid}")
  async def api_delete_grant(request: Request, gid: int):
    try:
      g = gw.policy.delete(gid)
    except LookupError as e:
      return refusal(e)
    # One for a host its app no longer has was letting no one in.
    return await _granted(request, "deleted", g, push=gw.policy.owned(g.app, g.host))

  return router
