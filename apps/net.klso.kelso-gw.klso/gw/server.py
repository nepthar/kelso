"""The gateway service: the visitor flow on :8000, the admin & route API on :8001.

Only Traefik reaches either. It serves :8001 on its own admin entrypoint, and
reaches :8000 as ForwardAuth (Host main:8000), as the sign-in
host, and as /.kelso/ on app hosts with gateway access.
"""

import asyncio
import hmac
import logging
import os
import re
import secrets
import string
import time
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import db
import throttle
import uvicorn
import uvloop
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

import apps

log = logging.getLogger("kelso.gw")
HERE = Path(__file__).parent
API_TOKEN = os.environ.get("GW_API_TOKEN", "")
VISITOR_COOKIE = "__Host-kelso_gw"
HOST_COOKIE = "__Host-kelso_gw_host"
ADMIN_COOKIE = "__Host-kelso_gw_admin"
OUR_COOKIES = {VISITOR_COOKIE, HOST_COOKIE}
COOKIE_MAX_AGE = 400 * 86400
CODE_SECONDS = 60
SIGN_IN_SECONDS = 0.05
NEEDS_LINK = "To open the admin page, run `kelso cmd kelso-gw admin-link` and open the link it prints."

templates = Jinja2Templates(HERE / "templates")
templates.env.filters["when"] = lambda t: time.strftime(
  "%Y-%m-%d %H:%M %Z", time.localtime(t)
)
codes: dict[str, dict] = {}
written: dict[int, float] = {}


def page(request, name, status=200, **context):
  return templates.TemplateResponse(request, name, context, status_code=status)


def message(request, text, status):
  return page(request, "message.html", status, text=text)


visitor = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
visitor.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


def _address(request):
  forwarded = request.headers.get("x-forwarded-for", "")
  return forwarded.split(",")[-1].strip() or request.client.host


def _set_cookie(response, name, token, **kwargs):
  response.set_cookie(
    name,
    token,
    max_age=COOKIE_MAX_AGE,
    secure=True,
    httponly=True,
    samesite="lax",
    **kwargs,
  )


def _return_host(app, ret):
  """The host of a return URL that is one of this gateway app's routes, or None."""
  if "\r" in ret or "\n" in ret:
    return None
  parts = urlsplit(ret)
  host = parts.netloc.lower()
  ok = host in app.hosts and parts.scheme == "https" and parts.path.startswith("/")
  return host if ok and db.access(app.id) == "gateway" else None


def _sign_in_url(app, ret):
  query = urlencode({"app": app.id, "return": ret})
  return f"{apps.origin(apps.auth_host())}/sign-in?{query}"


def _strip_cookies(raw):
  parts = [p.strip() for p in raw.split(";") if p.strip()]
  return "; ".join(p for p in parts if p.split("=", 1)[0].strip() not in OUR_COOKIES)


def _signed_in(request, app, host):
  """The passcode the browser's host link signed in to this app with, or None."""
  link = db.host_link(request.cookies.get(HOST_COOKIE))
  if not link or link["host"] != host or link["app"] != app.id:
    return None
  session = db.visitor_session_by_id(link["session_id"])
  if not session:
    return None
  now = time.time()
  if now - written.get(session["id"], 0) >= 60:
    db.touch_visitor_session(session["id"])
    for sid in [k for k, t in written.items() if now - t >= 60]:
      del written[sid]
    written[session["id"]] = now
  return db.sign_in_for(session["id"], app.id)


async def _start_sign_in(app_id: str, account: str, *, refresh: bool = False) -> dict:
  if not refresh and (cached := apps.cached_sign_in(app_id, account)) is not None:
    return cached
  return await asyncio.to_thread(apps.start_sign_in, app_id, account)


@visitor.get("/forward-auth")
async def forward_auth(request: Request):
  if apps.norm_host(request.url.hostname) != "main":
    return Response(status_code=404)
  h = request.headers
  host = apps.norm_host(h.get("x-forwarded-host", ""))
  app = apps.by_host(host)
  if not app or db.access(app.id) != "gateway":
    return Response("This host has no gateway access.", status_code=401)
  passcode = _signed_in(request, app, host)
  if not passcode:
    if "text/html" in h.get("accept", "") or h.get("sec-fetch-mode") == "navigate":
      uri = h.get("x-forwarded-uri") or "/"
      if not uri.startswith("/"):
        uri = "/" + uri
      ret = f"{apps.origin(host)}{uri}"
      return RedirectResponse(_sign_in_url(app, ret), status_code=302)
    return Response(status_code=401)
  out = {}
  if cookie := _strip_cookies(h.get("cookie", "")):
    out["Cookie"] = cookie
  if passcode["account"] and app.level == "header":
    try:
      started = await _start_sign_in(app.id, passcode["account"])
      out |= started["headers"]
    except RuntimeError as e:
      log.error("Could not sign a visitor in to %s: %s", app.id, e)
      return Response("Could not sign you in.", status_code=502)
  return Response(status_code=200, headers=out)


def _send_to_app(sid, app, ret):
  now = time.time()
  for code in [c for c, entry in codes.items() if entry["expires"] < now]:
    del codes[code]
  host = _return_host(app, ret)
  code = secrets.token_urlsafe(24)
  codes[code] = {
    "session": sid,
    "app": app.id,
    "host": host,
    "expires": now + CODE_SECONDS,
  }
  query = urlencode({"code": code, "return": ret})
  url = f"{apps.origin(host)}/.kelso/callback?{query}"
  return RedirectResponse(url, status_code=303)


def _passcode_page(request, app, ret, error="", status=200):
  return page(
    request,
    "sign_in.html",
    status,
    app=app,
    host=urlsplit(ret).netloc.lower(),
    ret=ret,
    error=error,
  )


def _is_auth_host(request):
  return apps.norm_host(request.url.hostname) == apps.auth_host()


def _same_origin(request, origin):
  return request.headers.get("origin") == origin


def _visitor_session(request):
  return db.visitor_session(request.cookies.get(VISITOR_COOKIE))


@visitor.get("/sign-in")
async def sign_in_page(
  request: Request, app: str = "", ret: str = Query("", alias="return")
):
  if not _is_auth_host(request):
    return Response(status_code=404)
  found = apps.loaded().get(app)
  if not found or not _return_host(found, ret):
    return message(request, "This sign-in link is not valid.", 400)
  session = _visitor_session(request)
  if session and db.sign_in_for(session["id"], found.id):
    return _send_to_app(session["id"], found, ret)
  return _passcode_page(request, found, ret)


@visitor.post("/sign-in")
async def sign_in(
  request: Request,
  app: str = Form(""),
  passcode: str = Form(""),
  ret: str = Form("", alias="return"),
):
  # Every answer takes at least this long, so how long one took says little
  # about why.
  started = time.monotonic()
  response = await _check_sign_in(request, app, passcode, ret)
  await asyncio.sleep(max(0, SIGN_IN_SECONDS - (time.monotonic() - started)))
  return response


async def _check_sign_in(request, app, passcode, ret):
  if not _is_auth_host(request):
    return Response(status_code=404)
  if not _same_origin(request, apps.origin(apps.auth_host())):
    return message(request, "This form was sent from another site.", 403)
  found = apps.loaded().get(app)
  if not found or not _return_host(found, ret):
    return message(request, "This sign-in link is not valid.", 400)
  address = _address(request)
  attempt = "sign-in %s app=%s address=%s passcode=%s"
  if wait := throttle.wait(address, app):
    log.info(attempt, "refused", app, address, "-")
    error = f"Too many wrong attempts for {found.name}. Try again in {wait} seconds."
    return _passcode_page(request, found, ret, error, 429)
  row = await asyncio.to_thread(db.match_passcode_rows, db.app_passcodes(app), passcode)
  if not row:
    log.info(attempt, "wrong", app, address, "-")
    throttle.fail(address, app)
    return _passcode_page(request, found, ret, "Wrong passcode.", 401)
  if row["account"] and found.level == "header":
    try:
      await _start_sign_in(found.id, row["account"], refresh=True)
    except RuntimeError as e:
      log.error("Could not sign a visitor in to %s: %s", app, e)
      return _passcode_page(request, found, ret, "Could not sign you in.", 502)
  log.info(attempt, "ok", app, address, row["name"])
  token = None
  session = _visitor_session(request)
  if session:
    sid = session["id"]
  else:
    agent = request.headers.get("user-agent", "")
    token, sid = db.new_visitor_session(address, agent)
  db.sign_in(sid, app, row["id"])
  response = _send_to_app(sid, found, ret)
  if token:
    _set_cookie(response, VISITOR_COOKIE, token)
  return response


def _landing(app, sid, ret):
  """Where a just-linked browser goes: the app's entry path when signed in as an account."""
  passcode = db.sign_in_for(sid, app.id)
  if not (passcode and passcode["account"]):
    return ret
  started = apps.cached_sign_in(app.id, passcode["account"])
  entry_path = (started or {}).get("entry_path") or ""
  if not entry_path:
    return ret
  parts = urlsplit(ret)
  path = parts.path or "/"
  if path == urlsplit(entry_path).path:
    return ret
  asked = quote(f"{path}?{parts.query}" if parts.query else path, safe="")
  entry = string.Template(entry_path).substitute(return_path=asked)
  return f"{parts.scheme}://{parts.netloc.lower()}{entry}"


@visitor.get("/.kelso/callback")
async def callback(
  request: Request, code: str = "", ret: str = Query("", alias="return")
):
  host = apps.norm_host(request.url.hostname)
  app = apps.by_host(host)
  if not app:
    return Response(status_code=404)
  entry = codes.pop(code, None)
  if not entry or entry["expires"] < time.time() or entry["host"] != host:
    back = ret if _return_host(app, ret) == host else f"{apps.origin(host)}/"
    return RedirectResponse(_sign_in_url(app, back), status_code=302)
  if _return_host(app, ret) != host:
    return message(request, "This sign-in link is not valid.", 400)
  token = db.link_host(entry["session"], app.id, host)
  response = RedirectResponse(_landing(app, entry["session"], ret), status_code=302)
  for name in request.cookies:
    if name != HOST_COOKIE:
      response.delete_cookie(name, path="/", secure=True)
  # Not "cookies": that clears the whole domain's, the sign-in host's included.
  response.headers["Clear-Site-Data"] = '"storage"'
  _set_cookie(response, HOST_COOKIE, token)
  return response


@visitor.get("/")
async def sign_in_home(request: Request):
  if not _is_auth_host(request):
    return Response(status_code=404)
  session = _visitor_session(request)
  signed_in = (
    [row["app"].rsplit(".", 1)[-1] for row in db.sign_ins(session["id"])]
    if session
    else []
  )
  return page(request, "home.html", signed_in=signed_in, domain=apps.DOMAIN)


@visitor.post("/sign-out")
async def sign_out(request: Request):
  if not _is_auth_host(request):
    return Response(status_code=404)
  if not _same_origin(request, apps.origin(apps.auth_host())):
    return message(request, "This form was sent from another site.", 403)
  if session := _visitor_session(request):
    db.end_visitor_session(session["id"])
    written.pop(session["id"], None)
  response = RedirectResponse("/", status_code=303)
  response.delete_cookie(VISITOR_COOKIE, path="/", secure=True)
  return response


admin = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
admin.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@admin.middleware("http")
async def admin_guard(request: Request, call_next):
  path = request.url.path
  if path.startswith("/api/"):
    auth = request.headers.get("authorization", "")
    ok = (
      bool(API_TOKEN)
      and auth.startswith("Bearer ")
      and hmac.compare_digest(auth[7:], API_TOKEN)
    )
    if not ok:
      return JSONResponse({"error": "Unauthorized"}, status_code=401)
    return await call_next(request)
  if path.startswith("/static/") or path == "/admin/enter":
    return await call_next(request)
  if request.method == "POST":
    # Always https to the browser: Traefik ends TLS in front of this listener.
    if not _same_origin(request, f"https://{request.headers.get('host')}"):
      return message(request, "This form was sent from another site.", 403)
  if not db.admin_session(request.cookies.get(ADMIN_COOKIE)):
    return message(request, NEEDS_LINK, 401)
  return await call_next(request)


class RoutePayload(BaseModel):
  app: str
  domain: str
  address: str
  port: int
  scheme: str = "http"
  sign_in: dict | None = None


@admin.get("/api/routes")
async def api_list_routes():
  return {
    "domain": apps.DOMAIN,
    "auth_subdomain": apps.AUTH_LABEL,
    "routes": [dict(row) for row in db.routes()],
  }


@admin.put("/api/routes/{subdomain}")
async def api_put_route(subdomain: str, body: RoutePayload):
  sub = subdomain.strip().lower()
  dom = body.domain.strip().lower()
  if dom != apps.DOMAIN:
    return JSONResponse(
      {"error": f"This gateway serves {apps.DOMAIN!r}, not {dom!r}"},
      status_code=400,
    )
  if sub == apps.AUTH_LABEL:
    return JSONResponse(
      {
        "error": f"{sub}.{dom} is reserved for the sign-in host",
        "host": f"{sub}.{dom}",
        "owner": "net.klso.kelso-gw",
      },
      status_code=409,
    )
  existing = db.route(sub)
  if existing and existing["app"] != body.app:
    return JSONResponse(
      {
        "error": f"{sub}.{dom} is owned by {existing['app']}",
        "host": f"{sub}.{dom}",
        "owner": existing["app"],
      },
      status_code=409,
    )
  db.put_route(sub, body.app, dom, body.address, body.port, body.scheme, body.sign_in)
  apps.clear_sign_in_cache(body.app)
  apps.write_traefik(db.all_access())
  return {"ok": True}


@admin.delete("/api/routes/{subdomain}")
async def api_delete_route(subdomain: str):
  sub = subdomain.strip().lower()
  existing = db.route(sub)
  db.delete_route(sub)
  if existing:
    apps.clear_sign_in_cache(existing["app"])
  apps.write_traefik(db.all_access())
  return {"ok": True}


@admin.get("/admin/enter")
async def admin_enter(request: Request, token: str = ""):
  session = db.enter_admin(token)
  if not session:
    return message(request, f"This link was used or is too old. {NEEDS_LINK}", 401)
  response = RedirectResponse("/admin", status_code=303)
  response.set_cookie(ADMIN_COOKIE, session, secure=True, httponly=True, samesite="lax")
  return response


@admin.get("/")
async def admin_root():
  return RedirectResponse("/admin", status_code=303)


def _admin_page(request, error="", status=200):
  loaded_apps = apps.loaded()
  access = db.all_access()
  passcodes = db.passcodes()
  ids = sorted(set(loaded_apps) | set(access) | {row["app"] for row in passcodes})
  rows = [
    {
      "id": app_id,
      "file": loaded_apps.get(app_id),
      "access": access.get(app_id, "open"),
      "passcodes": [row for row in passcodes if row["app"] == app_id],
    }
    for app_id in ids
  ]
  has_apps = bool(loaded_apps)
  has_gateway_passcode = any(access.get(row["app"]) == "gateway" for row in passcodes)
  sessions = db.visitor_sessions()
  return page(
    request,
    "admin.html",
    status,
    apps=rows,
    has_apps=has_apps,
    has_gateway_passcode=has_gateway_passcode,
    sessions=sessions,
    error=error,
    rate=db.settings["attempts_per_minute_global"],
    domain=apps.DOMAIN,
    auth_host=apps.auth_host(),
    public=[
      host
      for app in loaded_apps.values()
      if access.get(app.id, "open") == "open"
      for host in app.hosts
    ],
  )


@admin.get("/admin")
async def admin_home(request: Request):
  return _admin_page(request)


def _done():
  return RedirectResponse("/admin", status_code=303)


def _check_passcode(value):
  if len(value) < 6 or not value.isprintable():
    raise ValueError("A passcode needs at least 6 printable characters.")


@admin.post("/admin/access")
async def set_access(request: Request, app: str = Form(), access: str = Form()):
  if app not in apps.loaded():
    return _admin_page(request, f"{app} is not loaded on this gateway.", 400)
  if access in ("open", "own", "gateway"):
    db.set_access(app, access)
    apps.write_traefik(db.all_access())
  return _done()


@admin.post("/admin/passcodes")
async def add_passcode(
  request: Request,
  app: str = Form(),
  name: str = Form(""),
  passcode: str = Form(""),
  account: str = Form(""),
):
  found = apps.loaded().get(app)
  account = account.strip() or None
  try:
    if not found:
      raise ValueError(f"{app} is not loaded on this gateway.")
    if not name.strip():
      raise ValueError("A passcode needs a name.")
    _check_passcode(passcode)
    if account and found.level != "header":
      raise ValueError(f"{app} cannot sign anyone in as an account, only pass through.")
    if account and found.accounts and account not in found.accounts:
      raise ValueError(f"{app} has no account named {account}.")
    db.add_passcode(app, name.strip(), passcode, account)
  except ValueError as e:
    return _admin_page(request, str(e), 400)
  return _done()


@admin.post("/admin/passcodes/{pid}/change")
async def change_passcode(request: Request, pid: int, passcode: str = Form("")):
  try:
    _check_passcode(passcode)
    db.change_passcode(pid, passcode)
  except ValueError as e:
    return _admin_page(request, str(e), 400)
  return _done()


@admin.post("/admin/passcodes/{pid}/delete")
async def delete_passcode(pid: int):
  db.delete_passcode(pid)
  return _done()


@admin.post("/admin/passcodes/{pid}/end")
async def end_passcode_sign_ins(pid: int):
  db.end_passcode_sign_ins(pid)
  return _done()


@admin.post("/admin/sessions/{sid}/end")
async def end_session(sid: int):
  db.end_visitor_session(sid)
  return _done()


@admin.post("/admin/apps/delete")
async def forget_app(app: str = Form()):
  if app not in apps.loaded():
    db.forget_app(app)
    apps.write_traefik(db.all_access())
  return _done()


SUBDOMAIN = re.compile(
  r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*"
)
ADDRESS = re.compile(r"[A-Za-z0-9.:-]+")


@admin.post("/admin/routes")
async def add_route(
  request: Request,
  subdomain: str = Form(""),
  address: str = Form(""),
  port: int = Form(0),
  scheme: str = Form("http"),
):
  sub, address = subdomain.strip().lower(), address.strip().strip("[]")
  try:
    if not SUBDOMAIN.fullmatch(sub):
      raise ValueError("A name is letters, digits and dashes, such as nas or tv.media.")
    if sub == apps.AUTH_LABEL:
      raise ValueError(f"{sub}.{apps.DOMAIN} is the sign-in host.")
    if existing := db.route(sub):
      raise ValueError(f"{sub}.{apps.DOMAIN} already goes to {existing['app']}.")
    if not ADDRESS.fullmatch(address):
      raise ValueError("An address is a host name or an IP address, such as 10.0.0.20.")
    if not 0 < port < 65536:
      raise ValueError("A port is a number from 1 to 65535.")
    if scheme not in ("http", "https"):
      raise ValueError("A scheme is http or https.")
  except ValueError as e:
    return _admin_page(request, str(e), 400)
  db.put_route(sub, apps.OWN + sub, apps.DOMAIN, address, port, scheme)
  apps.write_traefik(db.all_access())
  return _done()


@admin.post("/admin/routes/delete")
async def delete_own_route(app: str = Form()):
  found = apps.loaded().get(app)
  if found and found.own_subdomain:
    db.delete_route(found.own_subdomain)
    db.forget_app(app)
    apps.write_traefik(db.all_access())
  return _done()


@admin.get("/admin/options")
async def options(request: Request):
  return page(request, "options.html", settings=db.settings, error="")


@admin.post("/admin/options")
async def set_options(request: Request):
  form = await request.form()
  try:
    values = {name: int(form.get(name) or 0) for name in db.DEFAULTS}
    if min(values.values()) < 1:
      raise ValueError
  except ValueError:
    return page(
      request,
      "options.html",
      400,
      settings=db.settings,
      error="Each is a number, 1 or more.",
    )
  for name, value in values.items():
    db.set_setting(name, value)
  return RedirectResponse("/admin/options", status_code=303)


async def main():
  logging.basicConfig(level=logging.INFO, format="%(message)s")
  db.connect()
  apps.write_traefik(db.all_access())
  plain = uvicorn.Config(visitor, host="0.0.0.0", port=8000, log_level="warning")
  behind = uvicorn.Config(admin, host="0.0.0.0", port=8001, log_level="warning")
  await asyncio.gather(uvicorn.Server(plain).serve(), uvicorn.Server(behind).serve())


if __name__ == "__main__":
  # asyncio.run would use the stock loop; uvicorn only picks uvloop when it
  # starts the loop itself.
  uvloop.run(main())
