"""The gateway service: the visitor flow on :8000, the admin page on :8443.

Only Traefik reaches :8000: as ForwardAuth (Host main:8000), as the sign-in
host, and as /.kelso/ on app hosts with gateway access.
"""

import asyncio
import logging
import os
import secrets
import time
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import db
import throttle
import uvicorn
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import apps

log = logging.getLogger("kelso.gw")
HERE = Path(__file__).parent
TLS = Path(os.environ.get("GW_DATA", "/data")) / "tls"
VISITOR_COOKIE = "kelso_gw"
HOST_COOKIE = "kelso_gw_host"
ADMIN_COOKIE = "__Host-kelso_gw_admin"
SECURE = "__Host-"
OUR_COOKIES = {
  VISITOR_COOKIE,
  HOST_COOKIE,
  SECURE + VISITOR_COOKIE,
  SECURE + HOST_COOKIE,
}
COOKIE_MAX_AGE = 400 * 86400
CODE_SECONDS = 60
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


def reload():
  gone = apps.scan()
  if gone is None:
    return
  for app_id in gone:
    db.end_app_sign_ins(app_id)
  apps.write_traefik(db.all_access())


visitor = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
visitor.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


def _address(request):
  forwarded = request.headers.get("x-forwarded-for", "")
  return forwarded.split(",")[-1].strip() or request.client.host


def _cookie(name, host):
  """The cookie's name on this host: `__Host-` wherever the connection is HTTPS."""
  return name if apps.host_domain(host) == apps.LOCAL else SECURE + name


def _set_cookie(response, name, host, token, **kwargs):
  secure = apps.host_domain(host) != apps.LOCAL
  response.set_cookie(
    _cookie(name, host),
    token,
    max_age=COOKIE_MAX_AGE,
    secure=secure,
    httponly=True,
    samesite="lax",
    **kwargs,
  )


def _return_host(app, ret, domain):
  """The host of a return URL under `domain` that is one of this app's routes, or None."""
  if not domain or "\r" in ret or "\n" in ret:
    return None
  parts = urlsplit(ret)
  host = parts.netloc.lower()
  ok = (
    host in app.hosts
    and apps.host_domain(host) == domain
    and parts.scheme == apps.scheme(domain)
    and parts.path.startswith("/")
  )
  return host if ok and db.access(app.id) == "gateway" else None


def _sign_in_url(app, ret):
  """The sign-in page for the app, on the sign-in host of the return URL's domain."""
  auth = apps.auth_host(apps.host_domain(urlsplit(ret).netloc))
  query = urlencode({"app": app.id, "return": ret})
  return f"{apps.origin(auth)}/sign-in?{query}"


def _strip_cookies(raw):
  parts = [p.strip() for p in raw.split(";") if p.strip()]
  return "; ".join(p for p in parts if p.split("=", 1)[0].strip() not in OUR_COOKIES)


def _signed_in(request, app, host):
  """The passcode the browser's host link signed in to this app with, or None."""
  link = db.host_link(request.cookies.get(_cookie(HOST_COOKIE, host)))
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
      if apps.needs_values(app):
        await asyncio.to_thread(apps.fetch_values, app)
      out |= apps.sign_in_headers(app, passcode["account"])
    except RuntimeError as e:
      log.error("Could not sign a visitor in to %s: %s", app.id, e)
      return Response("Could not sign you in.", status_code=502)
  return Response(status_code=200, headers=out)


def _send_to_app(sid, app, ret, domain):
  now = time.time()
  for code in [c for c, entry in codes.items() if entry["expires"] < now]:
    del codes[code]
  host = _return_host(app, ret, domain)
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
  plain = _domain(request) == apps.LOCAL
  host = urlsplit(ret).netloc.lower()
  return page(
    request,
    "sign_in.html",
    status,
    app=app,
    host=host,
    ret=ret,
    error=error,
    plain=plain,
  )


def _domain(request):
  """The domain whose sign-in host this request is for, or None."""
  host = apps.norm_host(request.url.hostname)
  domain = apps.host_domain(host)
  return domain if domain and host == apps.auth_host(domain) else None


def _same_origin(request, origin):
  return request.headers.get("origin") == origin


def _visitor_session(request):
  host = apps.norm_host(request.url.hostname)
  session = db.visitor_session(request.cookies.get(_cookie(VISITOR_COOKIE, host)))
  return session if session and session["domain"] == _domain(request) else None


@visitor.get("/sign-in")
async def sign_in_page(
  request: Request, app: str = "", ret: str = Query("", alias="return")
):
  domain = _domain(request)
  if not domain:
    return Response(status_code=404)
  found = apps.loaded.get(app)
  if not found or not _return_host(found, ret, domain):
    return message(request, "This sign-in link is not valid.", 400)
  session = _visitor_session(request)
  if session and db.sign_in_for(session["id"], found.id):
    return _send_to_app(session["id"], found, ret, domain)
  return _passcode_page(request, found, ret)


@visitor.post("/sign-in")
async def sign_in(
  request: Request,
  app: str = Form(""),
  passcode: str = Form(""),
  ret: str = Form("", alias="return"),
):
  domain = _domain(request)
  if not domain:
    return Response(status_code=404)
  host = apps.norm_host(request.url.hostname)
  if not _same_origin(request, apps.origin(host)):
    return message(request, "This form was sent from another site.", 403)
  found = apps.loaded.get(app)
  if not found or not _return_host(found, ret, domain):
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
      if apps.needs_values(found):
        await asyncio.to_thread(apps.fetch_values, found)
      apps.sign_in_headers(found, row["account"])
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
    token, sid = db.new_visitor_session(domain, address, agent)
  db.sign_in(sid, app, row["id"])
  response = _send_to_app(sid, found, ret, domain)
  if token:
    _set_cookie(response, VISITOR_COOKIE, host, token)
  return response


def _landing(app, sid, ret):
  """Where a just-linked browser goes: the app's entry path when signed in as an account."""
  passcode = db.sign_in_for(sid, app.id)
  if not (app.entry_path and passcode and passcode["account"]):
    return ret
  parts = urlsplit(ret)
  path = parts.path or "/"
  if path == urlsplit(app.entry_path).path:
    return ret
  asked = quote(f"{path}?{parts.query}" if parts.query else path, safe="")
  entry = apps.EnvTemplate(app.entry_path).substitute(return_path=asked)
  return f"{parts.scheme}://{parts.netloc.lower()}{entry}"


@visitor.get("/.kelso/callback")
async def callback(
  request: Request, code: str = "", ret: str = Query("", alias="return")
):
  host = apps.norm_host(request.url.hostname)
  app = apps.by_host(host)
  if not app:
    return Response(status_code=404)
  domain = apps.host_domain(host)
  entry = codes.pop(code, None)
  if not entry or entry["expires"] < time.time() or entry["host"] != host:
    back = ret if _return_host(app, ret, domain) == host else f"{apps.origin(host)}/"
    return RedirectResponse(_sign_in_url(app, back), status_code=302)
  if _return_host(app, ret, domain) != host:
    return message(request, "This sign-in link is not valid.", 400)
  token = db.link_host(entry["session"], app.id, host)
  response = RedirectResponse(_landing(app, entry["session"], ret), status_code=302)
  secure = domain != apps.LOCAL
  for name in request.cookies:
    if name != _cookie(HOST_COOKIE, host):
      response.delete_cookie(name, path="/", secure=secure)
  if secure:
    # Not "cookies": that clears the whole domain's, the sign-in host's included.
    response.headers["Clear-Site-Data"] = '"storage"'
  _set_cookie(response, HOST_COOKIE, host, token)
  return response


@visitor.get("/")
async def sign_in_home(request: Request):
  domain = _domain(request)
  if not domain:
    return Response(status_code=404)
  session = _visitor_session(request)
  signed_in = (
    [row["app"].rsplit(".", 1)[-1] for row in db.sign_ins(session["id"])]
    if session
    else []
  )
  return page(request, "home.html", signed_in=signed_in, domain=domain)


@visitor.post("/sign-out")
async def sign_out(request: Request):
  domain = _domain(request)
  if not domain:
    return Response(status_code=404)
  host = apps.norm_host(request.url.hostname)
  if not _same_origin(request, apps.origin(host)):
    return message(request, "This form was sent from another site.", 403)
  if session := _visitor_session(request):
    db.end_visitor_session(session["id"])
    written.pop(session["id"], None)
  response = RedirectResponse("/", status_code=303)
  secure = domain != apps.LOCAL
  response.delete_cookie(_cookie(VISITOR_COOKIE, host), path="/", secure=secure)
  return response


admin = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
admin.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@admin.middleware("http")
async def admin_guard(request: Request, call_next):
  path = request.url.path
  if path.startswith("/static/") or path == "/admin/enter":
    return await call_next(request)
  if request.method == "POST":
    if not _same_origin(
      request, f"{request.url.scheme}://{request.headers.get('host')}"
    ):
      return message(request, "This form was sent from another site.", 403)
  if not db.admin_session(request.cookies.get(ADMIN_COOKIE)):
    return message(request, NEEDS_LINK, 401)
  return await call_next(request)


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
  access = db.all_access()
  passcodes = db.passcodes()
  ids = sorted(set(apps.loaded) | set(access) | {row["app"] for row in passcodes})
  rows = [
    {
      "id": app_id,
      "file": apps.loaded.get(app_id),
      "access": access.get(app_id, "open"),
      "passcodes": [row for row in passcodes if row["app"] == app_id],
    }
    for app_id in ids
  ]
  has_apps = bool(apps.loaded)
  has_domain_route = bool(
    apps.DOMAIN
    and any(
      apps.host_domain(host) == apps.DOMAIN
      for app in apps.loaded.values()
      for host in app.hosts
    )
  )
  has_gateway_passcode = any(access.get(row["app"]) == "gateway" for row in passcodes)
  sessions = db.visitor_sessions()
  return page(
    request,
    "admin.html",
    status,
    apps=rows,
    has_apps=has_apps,
    has_domain_route=has_domain_route,
    has_gateway_passcode=has_gateway_passcode,
    sessions=sessions,
    error=error,
    rate=throttle.PER_APP,
    domain=apps.DOMAIN,
    acme_missing=[
      name
      for name, env in (
        ("acme_email", "GW_ACME_EMAIL"),
        ("dns_provider", "GW_DNS_PROVIDER"),
      )
      if apps.DOMAIN and not os.environ.get(env)
    ],
    auth_hosts=[apps.auth_host(d) for d in apps.domains()],
    public=[
      host
      for app in apps.loaded.values()
      if access.get(app.id, "open") == "open"
      for host in app.hosts
      if apps.host_domain(host) != apps.LOCAL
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
  if app not in apps.loaded:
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
  found = apps.loaded.get(app)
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
  if app not in apps.loaded:
    db.forget_app(app)
    apps.write_traefik(db.all_access())
  return _done()


async def _poll():
  while True:
    await asyncio.sleep(2)
    try:
      reload()
    except Exception:
      log.exception("Could not reload app files")


async def main():
  logging.basicConfig(level=logging.INFO, format="%(message)s")
  db.connect()
  reload()
  plain = uvicorn.Config(visitor, host="0.0.0.0", port=8000, log_level="warning")
  tls = uvicorn.Config(
    admin,
    host="0.0.0.0",
    port=8443,
    log_level="warning",
    ssl_certfile=TLS / "cert.pem",
    ssl_keyfile=TLS / "key.pem",
  )
  poll = asyncio.create_task(_poll())
  await asyncio.gather(uvicorn.Server(plain).serve(), uvicorn.Server(tls).serve())
  poll.cancel()


if __name__ == "__main__":
  asyncio.run(main())
