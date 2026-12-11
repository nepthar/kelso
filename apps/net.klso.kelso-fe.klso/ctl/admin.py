"""The admin pages: Live (kelso-fe's counters and request feed), the rule builder, and Rules."""

import asyncio
import hmac
import logging
import secrets
import time

import fe
import rules
import themes
import web
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from paths import local_path

log = logging.getLogger("kelso.fe.ctl")
SESSION_SECONDS = 12 * 3600
# Wrong admin passwords allowed a minute, from everyone together.
WRONG_PER_MINUTE = 10
SIGN_IN_SECONDS = 0.05
TOP_IPS = 5
POLLED = ("/live/requests", "/live/stats")


def _done(to: str) -> RedirectResponse:
  return RedirectResponse(to, status_code=303)


def tiles(stats: dict | None) -> dict[str, tuple[str, str]]:
  """The Live page's figures, by key: (value, a line under it)."""
  if not stats:
    return {}
  relay = stats.get("relay") or {}
  listed = stats.get("rules") or []
  enforcing = sum(r["mode"] == "enforce" and not r["expired"] for r in listed)
  return {
    "conns": (
      str(stats["active_conns"]),
      f"open · {stats['total_conns']} total · {stats['refused_conns']} refused",
    ),
    "dropped": (str(stats["dropped"]), "by IP policy"),
    "forced_auth": (str(stats["forced_auth"]), "sent to sign in by IP policy"),
    "bytes": (web.size(stats["bytes_in"]), f"in · {web.size(stats['bytes_out'])} out"),
    "relay": (
      ("connected" if relay.get("connected") else "down")
      if relay.get("addr")
      else "off",
      relay.get("addr", ""),
    ),
    "rules": (
      str(len(listed)),
      f"{enforcing} enforcing · {sum(r['hits'] for r in listed)} hits",
    ),
  }


async def _hung_up(request) -> None:
  while (await request.receive())["type"] != "http.disconnect":
    pass


def _network(ip: str) -> str:
  try:
    return rules.network(ip)
  except ValueError:
    return ""


def build_admin(ctl) -> FastAPI:
  app_web = ctl.web
  cfg = ctl.config
  cookie_name = "kelso_fe_admin" if cfg.dev_mode else "__Host-kelso_fe_admin"
  sessions: dict[str, float] = {}
  wrong: list[float] = []

  admin = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
  admin.mount("/static", StaticFiles(directory=web.HERE / "static"), name="static")
  admin.get("/stripes.css")(app_web.stripes_response)

  def signed_in(request, slide: bool) -> bool:
    token = request.cookies.get(cookie_name, "")
    if sessions.get(token, 0) < time.time():
      sessions.pop(token, None)
      return False
    if slide:
      sessions[token] = time.time() + SESSION_SECONDS
    return True

  @admin.middleware("http")
  async def guard(request: Request, call_next):
    path = request.url.path
    if path.startswith("/static/") or path == "/stripes.css":
      return await call_next(request)
    if request.method == "POST" and not cfg.dev_mode:
      if request.headers.get("origin") != f"https://{request.headers.get('host')}":
        return _message(request, "This form was sent from another site.", 403)
    # The Live page asks by itself, which is not the admin using it.
    polling = path in POLLED
    if path == "/sign-in" or signed_in(request, slide=not polling):
      return await call_next(request)
    if polling:
      return JSONResponse({"error": "Signed out"}, status_code=401)
    return _done("/sign-in")

  def _message(request, text, status):
    return app_web.page(request, "message.html", status, text=text)

  def _page(request, name, status=200, **context):
    context.setdefault("error", "")
    return app_web.page(
      request, name, status, here=context.pop("here", request.url.path), **context
    )

  async def _stats():
    """kelso-fe's stats and "", or None and why there are none."""
    try:
      return await ctl.stats(), ""
    except (fe.Down, fe.Refused) as e:
      return None, str(e)

  # -- Sign-in ----------------------------------------------------------------

  def _sign_in_page(request, error="", status=200):
    return app_web.page(request, "sign_in.html", status, error=error)

  @admin.get("/sign-in")
  async def sign_in_page(request: Request):
    return _sign_in_page(request)

  @admin.post("/sign-in")
  async def sign_in(request: Request, password: str = Form("")):
    started = time.monotonic()
    now = time.time()
    wrong[:] = [t for t in wrong if t > now - 60]
    address = web.client_address(request)
    if len(wrong) >= WRONG_PER_MINUTE:
      log.info("admin sign-in refused address=%s", address)
      return _sign_in_page(
        request, "Too many wrong attempts. Try again in a minute.", 429
      )
    # kelso will not start the app with admin_password unset; empty never matches.
    right = bool(cfg.admin_password) and hmac.compare_digest(
      password.encode(), cfg.admin_password.encode()
    )
    # Every answer takes as long, so how long one took says little.
    await asyncio.sleep(max(0, SIGN_IN_SECONDS - (time.monotonic() - started)))
    if not right:
      wrong.append(now)
      log.info("admin sign-in wrong address=%s", address)
      return _sign_in_page(request, "Wrong password.", 401)
    log.info("admin sign-in ok address=%s", address)
    token = secrets.token_urlsafe(32)
    sessions[token] = now + SESSION_SECONDS
    response = _done("/live")
    response.set_cookie(cookie_name, token, secure=True, httponly=True, samesite="lax")
    return response

  @admin.post("/sign-out")
  async def sign_out(request: Request):
    sessions.pop(request.cookies.get(cookie_name, ""), None)
    response = _done("/sign-in")
    response.delete_cookie(cookie_name, path="/", secure=True)
    return response

  @admin.post("/theme")
  async def set_theme(theme: str = Form(""), next: str = Form("")):
    if theme in themes.THEMES:
      ctl.store.set_setting("theme", theme)
    return _done(local_path(next) or "/live")

  @admin.get("/")
  async def root():
    return _done("/live")

  # -- Live -------------------------------------------------------------------

  @admin.get("/live")
  async def live(request: Request):
    stats, error = await _stats()
    return _page(
      request,
      "live.html",
      title="Live",
      error=error,
      fe_up=stats is not None,
      started_at=stats["started_at"] if stats else "",
      tiles=tiles(stats),
    )

  @admin.get("/live/stats")
  async def live_stats():
    stats, error = await _stats()
    started = stats["started_at"] if stats else ""
    hits = {r["id"]: r["hits"] for r in (stats or {}).get("rules") or []}
    return {"tiles": tiles(stats), "hits": hits, "started_at": started, "error": error}

  @admin.get("/live/requests")
  async def live_requests(
    request: Request,
    after: int | None = Query(None, ge=0),
    wait: int | None = Query(None, ge=1, le=fe.WAIT_MAX),
    started: str = "",
  ):
    """Requests past `after`, held up to `wait` seconds until there is one.

    `started` is the kelso-fe the page last heard from. One started since
    counts from 1 again, so the answer is its whole buffer, with `reset`.
    Leaving the page hangs up on kelso-fe too, so a held ask never outlives it.
    """
    stats, error = await _stats()
    if not stats:
      return JSONResponse({"entries": [], "error": error}, status_code=502)
    reset = bool(started) and started != stats["started_at"]
    if reset:
      after = wait = None
    asking = asyncio.create_task(ctl.fe.recent(after, wait))
    gone = asyncio.create_task(_hung_up(request))
    await asyncio.wait({asking, gone}, return_when=asyncio.FIRST_COMPLETED)
    gone.cancel()
    if not asking.done():
      asking.cancel()
      return Response(status_code=499)
    try:
      entries = asking.result()
    except (fe.Down, fe.Refused) as e:
      return JSONResponse({"entries": [], "error": str(e)}, status_code=502)
    for e in entries:
      e["browser"] = web.browser(e.get("user_agent", ""))
    return {
      "entries": entries,
      "started_at": stats["started_at"],
      "reset": reset,
      "error": "",
    }

  # -- The rule builder -------------------------------------------------------

  def _builder(request, form, ticked, error="", result=None, status=200, fe_up=True):
    return _page(
      request,
      "builder.html",
      status,
      title="New rule",
      here="/rules",
      back="/live",
      error=error,
      fe_up=fe_up,
      form=form,
      ticked=ticked,
      fields=rules.FIELDS,
      your_ip=web.client_address(request),
      ip_net=_network(form["ip"]),
      result=result,
    )

  @admin.get("/rules/new")
  async def new_rule(request: Request, seq: int | None = None):
    entry, error = None, ""
    if seq is not None:
      try:
        entry = next((e for e in await ctl.fe.recent() if e["seq"] == seq), None)
        if entry is None:
          error = "That request is no longer among the last 1,000 kelso-fe keeps."
      except (fe.Down, fe.Refused) as e:
        error = str(e)
    form, ticked = rules.form_from(entry, web.client_address(request))
    return _builder(request, form, ticked, error, fe_up=not error or bool(entry))

  async def _posted(request):
    posted = await request.form()
    form, _ = rules.form_from(None, "")
    form.update({k: v for k, v in posted.items() if k != "on"})
    return posted, form, set(posted.getlist("on"))

  @admin.post("/rules/test")
  async def test_rule(request: Request):
    posted, form, ticked = await _posted(request)
    try:
      rule = rules.build(posted, "r-test", rules.utcnow())
      found = await ctl.fe.test_rule(rule)
    except (ValueError, fe.Down) as e:
      return _builder(request, form, ticked, str(e), status=400)
    ips = found.get("ips") or {}
    yours = web.client_address(request)
    result = {
      "tested": found["tested"],
      "matched": found["matched"],
      "yours": ips.get(yours, 0),
      "top": sorted(ips.items(), key=lambda kv: -kv[1])[:TOP_IPS],
      "summary": rules.summary(rule),
    }
    return _builder(request, form, ticked, result=result)

  @admin.post("/rules")
  async def add_rule(request: Request):
    posted, form, ticked = await _posted(request)
    listed = ctl.store.rules()
    try:
      rule = rules.build(
        posted, rules.new_id({r["id"] for r in listed}), rules.utcnow()
      )
      await ctl.change(listed + [rule])
    except ValueError as e:
      return _builder(request, form, ticked, str(e), status=400)
    log.info("rule added id=%s %s", rule["id"], rules.summary(rule))
    return _done("/rules")

  # -- Rules ------------------------------------------------------------------

  async def _rules_page(request, error="", status=200):
    stats, down = await _stats()
    hits = {r["id"]: r["hits"] for r in (stats or {}).get("rules") or []}
    now = rules.utcnow()
    rows = [
      {
        "rule": r,
        "summary": rules.summary(r),
        "hits": hits.get(r["id"]),
        "expiry": rules.expiry(r, now),
      }
      for r in ctl.store.rules()
    ]
    return _page(
      request,
      "rules.html",
      status,
      title="Rules",
      here="/rules",
      error=error or down,
      fe_up=stats is not None,
      rows=rows,
    )

  @admin.get("/rules")
  async def rules_page(request: Request):
    return await _rules_page(request)

  async def _changed(request, listed):
    try:
      await ctl.change(listed)
    except fe.Refused as e:
      return await _rules_page(request, str(e), 400)
    return _done("/rules")

  def _find(listed, rule_id):
    return next((i for i, r in enumerate(listed) if r["id"] == rule_id), None)

  @admin.post("/rules/{rule_id}/mode")
  async def set_mode(request: Request, rule_id: str, mode: str = Form("")):
    listed = ctl.store.rules()
    i = _find(listed, rule_id)
    if i is None or mode not in rules.MODES:
      return await _rules_page(
        request, "That rule is gone, or that is not a mode.", 400
      )
    listed[i]["mode"] = mode
    log.info("rule mode id=%s mode=%s", rule_id, mode)
    return await _changed(request, listed)

  @admin.post("/rules/{rule_id}/move")
  async def move(request: Request, rule_id: str, to: str = Form("")):
    listed = ctl.store.rules()
    i = _find(listed, rule_id)
    j = None if i is None else i + {"up": -1, "down": 1}.get(to, 0)
    if i is None or j == i or not 0 <= j < len(listed):
      return _done("/rules")
    listed[i], listed[j] = listed[j], listed[i]
    return await _changed(request, listed)

  @admin.post("/rules/{rule_id}/delete")
  async def delete(request: Request, rule_id: str):
    listed = [r for r in ctl.store.rules() if r["id"] != rule_id]
    log.info("rule removed id=%s", rule_id)
    return await _changed(request, listed)

  return admin
