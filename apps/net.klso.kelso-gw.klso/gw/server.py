"""The gateway service: the visitor flow on :8000, the admin & route API on :8001.

Only Traefik reaches either. It serves :8001 on its own admin entrypoint, and
reaches :8000 as ForwardAuth (Host main:8000), as the sign-in
host, and as /.kelso/ on app hosts with gateway access.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import string
import time
from functools import cache
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, urlencode, urlsplit

import db
import icons
import stripes
import throttle
import uvicorn
import uvloop
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

import apps

log = logging.getLogger("kelso.gw")
HERE = Path(__file__).parent
API_TOKEN = os.environ.get("GW_API_TOKEN", "")
ADMIN_PASSWORD = os.environ.get("GW_ADMIN_PASSWORD", "")
VISITOR_COOKIE = "__Host-kelso_gw"
HOST_COOKIE = "__Host-kelso_gw_host"
ADMIN_COOKIE = "__Host-kelso_gw_admin"
# On an app's host from the moment the gateway sends a browser to sign in: the
# sign-in's answer is taken only from the browser that holds it.
STATE_COOKIE = "__Host-kelso_gw_state"
STATE_SECONDS = 3600
OUR_COOKIES = {VISITOR_COOKIE, HOST_COOKIE, STATE_COOKIE}
COOKIE_MAX_AGE = 400 * 86400
CODE_SECONDS = 60
SIGN_IN_SECONDS = 0.05
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
PASSWORD_LENGTH = 8
ACCESS_LOG = Path(os.environ.get("GW_ACCESS_LOG", "/log/access.log"))
ACCESS_LOG_BYTES = 8 * 1024 * 1024
ACCESS_LOG_TAIL = 64 * 1024
# The throttle's "app" for a domain account's password, which belongs to no app.
DOMAIN_SIGN_IN = "domain"
ACCOUNTS = "/admin/domain-accounts"
SAVED = {
  "profile": "Saved.",
  "password": "Password changed. Your other browsers were signed out.",
}

templates = Jinja2Templates(HERE / "templates")
templates.env.filters["when"] = lambda t: time.strftime(
  "%Y-%m-%d %H:%M %Z", time.localtime(t)
)
BROWSERS = [
  ("Edg/", "Edge"),
  ("OPR/", "Opera"),
  ("Firefox/", "Firefox"),
  ("Chrome/", "Chrome"),
  ("Safari/", "Safari"),
  ("curl/", "curl"),
]
SYSTEMS = [
  ("iPhone", "iPhone"),
  ("iPad", "iPad"),
  ("Android", "Android"),
  ("Mac OS X", "macOS"),
  ("Windows", "Windows"),
  ("CrOS", "ChromeOS"),
  ("Linux", "Linux"),
]


def browser(agent):
  """A short name for a user agent, such as "Firefox on macOS"."""
  name = next((n for key, n in BROWSERS if key in agent), "Unknown browser")
  system = next((n for key, n in SYSTEMS if key in agent), "")
  return f"{name} on {system}" if system else name


def ago(t):
  seconds = max(0, time.time() - t)
  for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
    if seconds >= size:
      n = int(seconds // size)
      return f"{n} {unit}{'s' if n > 1 else ''} ago"
  return "just now"


@cache
def asset(name):
  """A static file's URL, named by its contents so a browser never keeps an old one."""
  version = hashlib.blake2s((HERE / "static" / name).read_bytes(), digest_size=6)
  return f"/static/{name}?v={version.hexdigest()}"


INSTANCE_ID = os.environ.get("GW_ID", "").strip()
STRIPES_CSS = ":root {{ --stripe-1: {}; --stripe-2: {}; --stripe-3: {}; }}\n".format(
  *stripes.colors(INSTANCE_ID)
)
templates.env.globals.update(
  asset=asset,
  stripes_url=f"/stripes.css?v={stripes.version(INSTANCE_ID)}",
  app_name=apps.app_name,
  line_icon=icons.line_icon,
  mdi=icons.mdi,
  glyph=icons.glyph,
)
templates.env.filters["browser"] = browser
templates.env.filters["ago"] = ago
codes: dict[str, dict] = {}
# Browser storage a just-linked browser is to be given, by (visitor session, app, host).
handoffs: dict[tuple, dict] = {}
written: dict[int, float] = {}
# No page is framed, kept by the browser, or runs anything this gateway did not serve.
PAGE_HEADERS = {
  "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
  "X-Frame-Options": "DENY",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",
  "Cache-Control": "no-store",
}


def page(request, name, status=200, **context):
  return templates.TemplateResponse(
    request, name, context, status_code=status, headers=PAGE_HEADERS
  )


def message(request, text, status):
  return page(request, "message.html", status, text=text)


def stripes_css():
  return Response(STRIPES_CSS, media_type="text/css")


visitor = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
visitor.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
visitor.get("/stripes.css")(stripes_css)


def _address(request):
  forwarded = request.headers.get("x-forwarded-for", "")
  return forwarded.split(",")[-1].strip() or request.client.host


def _set_cookie(response, name, token, max_age=COOKIE_MAX_AGE):
  response.set_cookie(
    name, token, max_age=max_age, secure=True, httponly=True, samesite="lax"
  )


def _return_host(app, ret):
  """The host of a return URL that is one of this gateway app's routes, or None."""
  if "\r" in ret or "\n" in ret:
    return None
  parts = urlsplit(ret)
  host = parts.netloc.lower()
  ok = host in app.hosts and parts.scheme == "https" and parts.path.startswith("/")
  return host if ok and db.access(app.id) == "passcode" else None


def _to_sign_in(request, app, ret):
  """Sends a browser on an app's host to sign in, and marks it as the one that asked."""
  state = request.cookies.get(STATE_COOKIE) or secrets.token_urlsafe(24)
  query = urlencode({"app": app.id, "return": ret, "state": db.digest(state)})
  url = f"{apps.origin(apps.auth_host())}/sign-in?{query}"
  response = RedirectResponse(url, status_code=302)
  _set_cookie(response, STATE_COOKIE, state, STATE_SECONDS)
  return response


def _strip_cookies(raw):
  parts = [p.strip() for p in raw.split(";") if p.strip()]
  return "; ".join(p for p in parts if p.split("=", 1)[0].strip() not in OUR_COOKIES)


def _seen(session):
  """Records that a session was just used, at most once a minute."""
  now = time.time()
  if session and now - written.get(session["id"], 0) >= 60:
    db.touch_visitor_session(session["id"])
    for sid in [k for k, t in written.items() if now - t >= 60]:
      del written[sid]
    written[session["id"]] = now
  return session


def _navigating(request):
  h = request.headers
  if h.get("x-forwarded-method", "GET").upper() not in ("GET", "HEAD"):
    return False
  return "text/html" in h.get("accept", "") or h.get("sec-fetch-mode") == "navigate"


def _signed_in(request, app, host):
  """The account mapping the browser's host link is in this app by, or None."""
  link = db.host_link(request.cookies.get(HOST_COOKIE))
  if not link or link["host"] != host or link["app"] != app.id:
    return None
  # An app session past its time is started again the next time the browser
  # opens a page, which can take a new one; its other requests go on as they are.
  if link["expires"] and link["expires"] < time.time() and _navigating(request):
    return None
  session = _seen(db.visitor_session_by_id(link["session_id"]))
  return db.sign_in_for(session, app.id) if session else None


@visitor.get("/forward-auth")
async def forward_auth(request: Request):
  if apps.norm_host(request.url.hostname) != "main":
    return Response(status_code=404)
  h = request.headers
  host = apps.norm_host(h.get("x-forwarded-host", ""))
  app = apps.by_host(host)
  if not app or db.access(app.id) != "passcode":
    return Response("This host has no gateway access.", status_code=401)
  mapping = _signed_in(request, app, host)
  if not mapping:
    if _navigating(request):
      uri = h.get("x-forwarded-uri") or "/"
      if not uri.startswith("/"):
        uri = "/" + uri
      ret = f"{apps.origin(host)}{uri}"
      return _to_sign_in(request, app, ret)
    return Response(status_code=401)
  out = {}
  if cookie := _strip_cookies(h.get("cookie", "")):
    out["Cookie"] = cookie
  if mapping["account"] and app.sends_headers:
    try:
      started = await apps.start_sign_in(app.id, mapping["account"])
      out |= started["headers"]
    except RuntimeError as e:
      log.error("Could not sign a visitor in to %s: %s", app.id, e)
      return Response("Could not sign you in.", status_code=502)
  return Response(status_code=200, headers=out)


def _send_to_app(sid, app, ret, state):
  now = time.time()
  for code in [c for c, entry in codes.items() if entry["expires"] < now]:
    del codes[code]
  host = _return_host(app, ret)
  code = secrets.token_urlsafe(24)
  codes[code] = {
    "session": sid,
    "app": app.id,
    "host": host,
    "state": state,
    "expires": now + CODE_SECONDS,
  }
  query = urlencode({"code": code, "return": ret})
  url = f"{apps.origin(host)}/.kelso/callback?{query}"
  return RedirectResponse(url, status_code=303)


def _app_sign_in_page(request, app, ret, state, error="", status=200, domain_error=""):
  return page(
    request,
    "sign_in.html",
    status,
    app=app,
    host=urlsplit(ret).netloc.lower(),
    ret=ret,
    state=state,
    error=error,
    domain_error=domain_error,
    passcodes=bool(db.app_passcodes(app.id)),
    domain=apps.DOMAIN,
  )


def _unauthorized(request, app, session):
  return page(request, "unauthorized.html", 403, app=app, username=session["username"])


def _is_auth_host(request):
  return apps.norm_host(request.url.hostname) == apps.auth_host()


def _same_origin(request, origin):
  return request.headers.get("origin") == origin


def _not_our_form(request):
  """The response refusing a form the sign-in host did not serve, or None."""
  if not _is_auth_host(request):
    return Response(status_code=404)
  if not _same_origin(request, apps.origin(apps.auth_host())):
    return message(request, "This form was sent from another site.", 403)
  return None


# Sign-ins checked at once. Few, so a burst of them cannot all get past the
# throttle before the first is found wrong, and scrypt's 16 MB each stays small.
_checking = asyncio.Semaphore(2)


async def _attempt(address, bucket, check):
  """(seconds the throttle makes this attempt wait, what `check` found if it ran)."""
  async with _checking:
    if wait := throttle.wait(address, bucket):
      check.close()
      return wait, None
    found = await check
    if not found:
      throttle.fail(address, bucket)
    return 0, found


async def _steadily(checking):
  """Every sign-in answer takes at least this long, so how long one took says little."""
  started = time.monotonic()
  response = await checking
  await asyncio.sleep(max(0, SIGN_IN_SECONDS - (time.monotonic() - started)))
  return response


def _visitor_session(request):
  return _seen(db.visitor_session(request.cookies.get(VISITOR_COOKIE)))


@visitor.get("/sign-in")
async def sign_in_page(
  request: Request,
  app: str = "",
  ret: str = Query("", alias="return"),
  state: str = "",
):
  if not _is_auth_host(request):
    return Response(status_code=404)
  found = apps.loaded().get(app)
  if not found or not _return_host(found, ret):
    return message(request, "This sign-in link is not valid.", 400)
  session = _visitor_session(request)
  if session and db.sign_in_for(session, found.id):
    return _send_to_app(session["id"], found, ret, state)
  if session and session["domain_account_id"]:
    return _unauthorized(request, found, session)
  return _app_sign_in_page(request, found, ret, state)


@visitor.post("/sign-in")
async def sign_in(
  request: Request,
  app: str = Form(""),
  passcode: str = Form(""),
  ret: str = Form("", alias="return"),
  state: str = Form(""),
):
  return await _steadily(_check_sign_in(request, app, passcode, ret, state))


async def _check_sign_in(request, app, passcode, ret, state):
  if refusal := _not_our_form(request):
    return refusal
  found = apps.loaded().get(app)
  if not found or not _return_host(found, ret):
    return message(request, "This sign-in link is not valid.", 400)
  session = _visitor_session(request)
  if session and session["domain_account_id"]:
    return _unauthorized(request, found, session)
  address = _address(request)
  attempt = "sign-in %s app=%s address=%s passcode=%s"
  wait, row = await _attempt(address, app, db.match_passcode(app, passcode))
  if wait:
    log.info(attempt, "refused", app, address, "-")
    error = f"Too many wrong attempts for {found.name}. Try again in {wait} seconds."
    return _app_sign_in_page(request, found, ret, state, error, 429)
  if not row:
    log.info(attempt, "wrong", app, address, "-")
    return _app_sign_in_page(request, found, ret, state, "Wrong passcode.", 401)
  log.info(attempt, "ok", app, address, row["name"])
  token = None
  if session:
    sid = session["id"]
  else:
    agent = request.headers.get("user-agent", "")
    token, sid = db.new_visitor_session(address, agent)
  db.sign_in(sid, app, row["id"])
  response = _send_to_app(sid, found, ret, state)
  if token:
    _set_cookie(response, VISITOR_COOKIE, token)
  return response


def _landing(entry_path, ret):
  """Where a just-linked browser goes: the app's entry path, if it has one, then `ret`."""
  if not entry_path:
    return ret
  parts = urlsplit(ret)
  path = parts.path or "/"
  if path == urlsplit(entry_path).path:
    return ret
  asked = quote(f"{path}?{parts.query}" if parts.query else path, safe="")
  entry = string.Template(entry_path).substitute(return_path=asked)
  return f"{parts.scheme}://{parts.netloc.lower()}{entry}"


# Held per app while a browser is linked or an app session is ended, so the
# sweep never ends one a browser is being given, even after its visitor session ends.
_app_session_locks: dict[str, asyncio.Lock] = {}


def _app_session_lock(app_id):
  return _app_session_locks.setdefault(app_id, asyncio.Lock())


@visitor.get("/.kelso/callback")
async def callback(
  request: Request, code: str = "", ret: str = Query("", alias="return")
):
  host = apps.norm_host(request.url.hostname)
  app = apps.by_host(host)
  if not app:
    return Response(status_code=404)
  entry = codes.pop(code, None)
  good = (
    entry
    and entry["expires"] >= time.time()
    and entry["host"] == host
    and entry["app"] == app.id
  )
  # Only the browser the gateway sent to sign in holds the state its code was made for.
  state = request.cookies.get(STATE_COOKIE)
  good = good and bool(state) and hmac.compare_digest(entry["state"], db.digest(state))
  # A session can end between the sign-in and this request.
  session = good and db.visitor_session_by_id(entry["session"])
  mapping = session and db.sign_in_for(session, app.id)
  if not mapping:
    back = ret if _return_host(app, ret) == host else f"{apps.origin(host)}/"
    return _to_sign_in(request, app, back)
  if _return_host(app, ret) != host:
    return message(request, "This sign-in link is not valid.", 400)
  sid = session["id"]
  async with _app_session_lock(app.id):
    return await _link(request, app, host, sid, _account(app, mapping), ret)


def _account(app, mapping):
  """The app account a mapping signs a visitor in as, when the gateway can do that."""
  return mapping["account"] if app.signs_in_as_account else None


async def _link(request, app, host, sid, account, ret):
  """Links a browser to an app's host, signing it in as `account` first.

  The caller holds the lock for this app.
  """
  started = {}
  asid = ""
  existed = bool(db.app_session(sid, app.id, host))
  try:
    if account:
      # The app's host is asked each time a browser is linked, so a changed
      # sign-in is picked up; the same id each time, so an app session is replaced.
      asid = db.make_app_session(sid, app.id, host) if app.starts_app_sessions else ""
      started = await apps.start_sign_in(
        app.id, account, origin=apps.origin(host), session_id=asid
      )
    landing = _landing(started.get("entry_path"), ret)
  except apps.Refused as e:
    log.info("%s refused a visitor: %s", app.id, e)
    if not existed and asid:
      db.delete_app_session(asid)
    db.unlink_host_for(sid, app.id, host)
    if existed:
      sign_ins_ended.set()
    return message(request, f"{app.name} will not let you in: {e}", 403)
  except (RuntimeError, KeyError, ValueError) as e:
    log.error("Could not sign a visitor in to %s: %s", app.id, e)
    return message(request, f"Could not sign you in to {app.name}.", 502)
  # The visitor's sign-in can end or change while the app's host answers. What
  # was started is then not given to the browser, and the sweep ends it.
  session = db.visitor_session_by_id(sid)
  mapping = session and db.sign_in_for(session, app.id)
  if not mapping or _account(app, mapping) != account:
    return _to_sign_in(request, app, ret)
  # An app session this link does not carry on is the sweep's to end.
  if not started.get("session"):
    if not existed and asid:
      db.delete_app_session(asid)
    elif db.detach_app_session(sid, app.id, host):
      sign_ins_ended.set()
  expires_in = started.get("expires_in")
  token = db.link_host(sid, app.id, host, expires_in and time.time() + expires_in)
  if storage := started.get("local_storage"):
    now = time.time()
    for key in [k for k, e in handoffs.items() if e["expires"] < now]:
      del handoffs[key]
    handoffs[(sid, app.id, host)] = {
      "storage": storage,
      "landing": landing,
      "expires": now + CODE_SECONDS,
    }
    landing = f"{apps.origin(host)}/.kelso/handoff"
  response = RedirectResponse(landing, status_code=302)
  cookies = started.get("cookies", {})
  for name in request.cookies:
    if name != HOST_COOKIE and name not in cookies:
      response.delete_cookie(name, path="/", secure=True)
  # Not "cookies": that clears the whole domain's, the sign-in host's included.
  response.headers["Clear-Site-Data"] = '"storage"'
  _set_cookie(response, HOST_COOKIE, token)
  for name, value in cookies.items():
    # Written out, not through set_cookie, which would quote a value holding / or =.
    # Not HttpOnly: the app's own script may read it.
    response.headers.append(
      "set-cookie",
      f"{name}={value}; Max-Age={COOKIE_MAX_AGE}; Path=/; SameSite=lax; Secure",
    )
  return response


def _own_link(request):
  """This browser's link to the app whose host it asked, and that app; either may be None."""
  host = apps.norm_host(request.url.hostname)
  app = apps.by_host(host)
  link = app and db.host_link(request.cookies.get(HOST_COOKIE))
  ok = link and link["host"] == host and link["app"] == app.id
  return (link if ok else None), app


@visitor.get("/.kelso/open")
async def open_app(request: Request):
  """Links this browser to the app again: the way back after signing out inside the app."""
  host = apps.norm_host(request.url.hostname)
  app = apps.by_host(host)
  if not app or db.access(app.id) != "passcode":
    return Response(status_code=404)
  return _to_sign_in(request, app, f"{apps.origin(host)}/")


@visitor.get("/.kelso/handoff")
async def handoff(request: Request):
  """Gives a just-linked browser the app session's storage, then opens the app."""
  link, app = _own_link(request)
  if not app:
    return Response(status_code=404)
  key = link and (link["session_id"], link["app"], link["host"])
  entry = handoffs.pop(key, None)
  if not entry or entry["expires"] < time.time():
    return RedirectResponse("/", status_code=302)
  data = {"storage": entry["storage"], "landing": entry["landing"]}
  return page(request, "handoff.html", app=app, data=data)


@visitor.get("/.kelso/handoff.js")
async def handoff_js():
  return FileResponse(HERE / "static" / "js" / "handoff.js", headers=PAGE_HEADERS)


def _home(request, error="", status=200):
  session = _visitor_session(request)
  if session and session["domain_account_id"]:
    return _own_page(request, session, error, status)
  loaded_apps = apps.loaded()
  signed_in = [
    (
      loaded_apps[row["app"]],
      bool(row["account"]) and loaded_apps[row["app"]].signs_in_as_account,
    )
    for row in (db.session_sign_ins(session["id"]) if session else [])
    if row["app"] in loaded_apps
  ]
  return page(
    request,
    "home.html",
    status,
    signed_in=signed_in,
    domain=apps.DOMAIN,
    welcome=db.settings["welcome"],
    error=error,
  )


def _own_page(request, session, error="", status=200):
  """A signed-in domain account's own page: its apps, profile, password and browsers."""
  loaded_apps = apps.loaded()
  access = db.all_access()
  aid = session["domain_account_id"]
  return page(
    request,
    "own.html",
    status,
    domain_account=db.domain_account(aid),
    domain=apps.DOMAIN,
    # (the app, whether it has gateway access, the app account of the grant)
    grants=[
      (loaded_apps[g["app"]], access.get(g["app"]) == "passcode", g["account"])
      for g in db.grants_of(aid)
      if g["app"] in loaded_apps
    ],
    sessions=db.domain_account_sessions(aid),
    this_session=session["id"],
    error=error,
    saved=SAVED.get(request.query_params.get("saved", ""), ""),
  )


@visitor.get("/")
async def sign_in_home(request: Request):
  if not _is_auth_host(request):
    return Response(status_code=404)
  return _home(request)


@visitor.post("/domain-sign-in")
async def domain_sign_in(
  request: Request,
  username: str = Form(""),
  password: str = Form(""),
  app: str = Form(""),
  ret: str = Form("", alias="return"),
  state: str = Form(""),
):
  checking = _check_domain_sign_in(request, username, password, app, ret, state)
  return await _steadily(checking)


async def _check_domain_sign_in(request, username, password, app, ret, state):
  """Signs a browser in to the domain: on to the app it came for, or to the front page."""
  if refusal := _not_our_form(request):
    return refusal
  found = apps.loaded().get(app) if app else None
  if app and not (found and _return_host(found, ret)):
    return message(request, "This sign-in link is not valid.", 400)

  def again(error, status):
    if found:
      return _app_sign_in_page(
        request, found, ret, state, status=status, domain_error=error
      )
    return _home(request, error, status)

  address = _address(request)
  name = username.strip().lower().removesuffix("@" + apps.DOMAIN)
  attempt = "domain sign-in %s address=%s domain_account=%s"
  checking = db.check_domain_account(name, password)
  wait, domain_account = await _attempt(address, DOMAIN_SIGN_IN, checking)
  if wait:
    log.info(attempt, "refused", address, "-")
    return again(f"Too many wrong attempts. Try again in {wait} seconds.", 429)
  if not domain_account:
    log.info(attempt, "wrong", address, "-")
    return again("Wrong username or password.", 401)
  log.info(attempt, "ok", address, name)
  if old := _visitor_session(request):
    _end_session(old["id"])
  agent = request.headers.get("user-agent", "")
  token, sid = db.new_visitor_session(address, agent, domain_account["id"])
  session = db.visitor_session_by_id(sid)
  if not found:
    response = RedirectResponse("/", status_code=303)
  elif db.sign_in_for(session, found.id):
    response = _send_to_app(sid, found, ret, state)
  else:
    response = _unauthorized(request, found, session)
  _set_cookie(response, VISITOR_COOKIE, token)
  return response


def _own_session(request):
  """A domain sign-in's session for a form of its own page, or the response refusing it."""
  if refusal := _not_our_form(request):
    return None, refusal
  session = _visitor_session(request)
  if not (session and session["domain_account_id"]):
    return None, RedirectResponse("/", status_code=303)
  return session, None


@visitor.post("/own/profile")
async def set_profile(request: Request, name: str = Form(""), email: str = Form("")):
  session, refusal = _own_session(request)
  if refusal:
    return refusal
  name, email = name.strip(), email.strip()
  if len(name) > 100:
    return _own_page(request, session, "A name is at most 100 characters.", 400)
  if len(email) > 200 or (email and "@" not in email):
    return _own_page(request, session, "That is not an email address.", 400)
  db.set_profile(session["domain_account_id"], name, email)
  return RedirectResponse("/?saved=profile", status_code=303)


@visitor.post("/own/password")
async def set_password(
  request: Request, current: str = Form(""), password: str = Form("")
):
  session, refusal = _own_session(request)
  if refusal:
    return refusal
  address, name = _address(request), session["username"]
  checking = db.check_domain_account(name, current)
  wait, right = await _attempt(address, DOMAIN_SIGN_IN, checking)
  if wait:
    error = f"Too many wrong attempts. Try again in {wait} seconds."
    return _own_page(request, session, error, 429)
  if not right:
    return _own_page(request, session, "Wrong current password.", 401)
  if len(password) < PASSWORD_LENGTH:
    error = f"A password needs at least {PASSWORD_LENGTH} characters."
    return _own_page(request, session, error, 400)
  aid = session["domain_account_id"]
  await db.set_password(aid, password, session["id"])
  sign_ins_ended.set()
  log.info(
    "domain account password changed domain_account=%s address=%s", name, address
  )
  return RedirectResponse("/?saved=password", status_code=303)


@visitor.post("/own/sessions/{sid}/end")
async def end_own_session(request: Request, sid: int):
  session, refusal = _own_session(request)
  if refusal:
    return refusal
  if sid == session["id"]:
    return _sign_out(session)
  mine = db.domain_account_sessions(session["domain_account_id"])
  if any(row["id"] == sid for row in mine):
    _end_session(sid)
  return RedirectResponse("/", status_code=303)


def _end_session(sid):
  db.end_visitor_session(sid)
  written.pop(sid, None)
  sign_ins_ended.set()


def _sign_out(session):
  if session:
    _end_session(session["id"])
  response = RedirectResponse("/", status_code=303)
  response.delete_cookie(VISITOR_COOKIE, path="/", secure=True)
  return response


@visitor.post("/sign-out")
async def sign_out(request: Request):
  if refusal := _not_our_form(request):
    return refusal
  return _sign_out(_visitor_session(request))


admin = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
admin.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
admin.get("/stripes.css")(stripes_css)


@admin.middleware("http")
async def admin_guard(request: Request, call_next):
  response = await _guard(request, call_next)
  if request.method != "GET":
    # Most changes here can end sign-ins; the sweep finds out which.
    sign_ins_ended.set()
  return response


async def _guard(request, call_next):
  path = request.url.path
  if path.startswith("/api/"):
    request.state.made_by = _api_caller(request.headers.get("authorization", ""))
    if not request.state.made_by:
      return JSONResponse({"error": "Unauthorized"}, status_code=401)
    return await call_next(request)
  if path.startswith("/static/") or path == "/stripes.css":
    return await call_next(request)
  if request.method == "POST":
    # Always https to the browser: Traefik ends TLS in front of this listener.
    if not _same_origin(request, f"https://{request.headers.get('host')}"):
      return message(request, "This form was sent from another site.", 403)
  # The Status page asks for new requests by itself, which is not the admin using it.
  polling = path == "/admin/status/requests"
  cookie = request.cookies.get(ADMIN_COOKIE)
  if path == "/admin/sign-in" or db.admin_session(cookie, slide=not polling):
    return await call_next(request)
  if polling:
    return JSONResponse({"error": "Signed out"}, status_code=401)
  return RedirectResponse("/admin/sign-in", status_code=303)


def _api_caller(auth):
  """The name of the token a route API request carries, or None."""
  return db.token_name(auth[7:]) if auth.startswith("Bearer ") else None


def _token_refusal(who, body):
  """Why a token may not put this route, or None.

  A token sets `sign_in` only with an address, where its sign-ins are then
  asked for: otherwise this host's kelsod would hand its own app's sign-in to
  the token's route.
  """
  if "@" in body.app:
    return "An app id cannot hold @."
  if body.sign_in and not db.token_address(who):
    return "A token sets sign_in only when it has a kelso host's address."
  if body.app.startswith(apps.OWN):
    return f"{apps.OWN}… app ids are for routes added on the admin page."
  return None


class RoutePayload(BaseModel):
  app: str
  domain: str
  address: str
  port: int
  scheme: str = "http"
  sign_in: dict | None = None


@admin.get("/api/routes")
async def api_list_routes(request: Request):
  # A caller sees its own apps by the ids it sent, and others' as this gateway
  # names them.
  mine = "@" + request.state.made_by
  return {
    "domain": apps.DOMAIN,
    "auth_subdomain": apps.AUTH_LABEL,
    "routes": [
      dict(row) | {"app": row["app"].removesuffix(mine)} for row in db.routes()
    ],
  }


@admin.put("/api/routes/{subdomain}")
async def api_put_route(request: Request, subdomain: str, body: RoutePayload):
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
  who = request.state.made_by
  if refusal := _token_refusal(who, body):
    return JSONResponse({"error": refusal}, status_code=403)
  # The token's name is in the app's key, so a token replaces only its own routes.
  app = apps.app_key(body.app, who)
  existing = db.route(sub)
  if existing and existing["app"] != app:
    return JSONResponse(
      {
        "error": f"{sub}.{dom} is owned by {existing['app']}",
        "host": f"{sub}.{dom}",
        "owner": existing["app"],
      },
      status_code=409,
    )
  db.put_route(
    sub,
    app,
    dom,
    body.address,
    body.port,
    body.scheme,
    body.sign_in,
    made_by=who,
  )
  apps.clear_sign_in_cache(app)
  apps.write_traefik(db.all_access())
  return {"ok": True}


@admin.delete("/api/routes/{subdomain}")
async def api_delete_route(request: Request, subdomain: str):
  sub = subdomain.strip().lower()
  existing = db.route(sub)
  who = request.state.made_by
  if existing and existing["made_by"] != who:
    return JSONResponse(
      {"error": f"{sub} was made by {existing['made_by']}, not {who}."},
      status_code=403,
    )
  db.delete_route(sub)
  if existing:
    apps.clear_sign_in_cache(existing["app"])
  apps.write_traefik(db.all_access())
  return {"ok": True}


def _sign_in_page(request, error="", status=200):
  return page(
    request,
    "admin_sign_in.html",
    status,
    error=error,
  )


@admin.get("/admin/sign-in")
async def admin_sign_in_page(request: Request):
  return _sign_in_page(request)


@admin.post("/admin/sign-in")
async def admin_sign_in(request: Request, password: str = Form("")):
  return await _steadily(_check_admin_password(request, password))


async def _check_admin_password(request, password):
  address = _address(request)
  # kelso will not start the app with admin_password unset; empty never matches.
  right = bool(ADMIN_PASSWORD) and hmac.compare_digest(
    password.encode(), ADMIN_PASSWORD.encode()
  )
  if not right:
    log.info("admin sign-in wrong address=%s", address)
    return _sign_in_page(request, "Wrong password.", 401)
  log.info("admin sign-in ok address=%s", address)
  response = RedirectResponse("/admin", status_code=303)
  response.set_cookie(
    ADMIN_COOKIE, db.new_admin_session(), secure=True, httponly=True, samesite="lax"
  )
  return response


@admin.post("/admin/sign-out")
async def admin_sign_out(request: Request):
  db.end_admin_session(request.cookies.get(ADMIN_COOKIE))
  response = RedirectResponse("/admin/sign-in", status_code=303)
  response.delete_cookie(ADMIN_COOKIE, path="/", secure=True)
  return response


@admin.get("/")
@admin.get("/admin")
async def admin_root():
  return RedirectResponse("/admin/status", status_code=303)


def _admin(request, name, status=200, **context):
  return page(
    request,
    name,
    status,
    domain=apps.DOMAIN,
    here=context.pop("here", request.url.path),
    **context,
  )


ISSUER = "{}, by DNS-01 at {}".format(
  os.environ.get("GW_ACME_CA", "").strip() or "Let's Encrypt",
  os.environ.get("GW_DNS_PROVIDER", "").strip(),
)


def _certificates(loaded_apps):
  """Each certificate the gateway serves: its names and who issues it."""
  nested = sorted(
    {
      f"*.{parent}"
      for app in loaded_apps.values()
      for host in app.hosts
      if (parent := host.split(".", 1)[1]) != apps.DOMAIN
    }
  )
  return [
    ([apps.DOMAIN, f"*.{apps.DOMAIN}"], ISSUER),
    *(([name], ISSUER) for name in nested),
    (["this admin page"], "Traefik, self-signed"),
  ]


class RouteRow(NamedTuple):
  host: str
  app: apps.App
  access: str
  upstream: str


def _route_rows(loaded_apps, access):
  rows = [
    RouteRow(host, app, access.get(app.id, "pass"), upstream)
    for app in loaded_apps.values()
    for host, upstream in app.routes
  ]
  return sorted(rows, key=lambda r: r.host)


def _status_page(request, error="", status=200):
  loaded_apps = apps.loaded()
  return _admin(
    request,
    "status.html",
    status,
    title="Status",
    here="/admin/status",
    error=error,
    routes=_route_rows(loaded_apps, db.all_access()),
    auth_host=apps.auth_host(),
    certificates=_certificates(loaded_apps),
    sessions=db.visitor_sessions(),
  )


@admin.get("/admin/status")
async def admin_status(request: Request):
  return _status_page(request)


def _requests(after):
  """Requests Traefik logged past byte `after` of its access log, and where to read next."""
  try:
    with ACCESS_LOG.open("rb") as f:
      size = os.fstat(f.fileno()).st_size
      # No place yet, or the log was emptied since: start near its end.
      fresh = after is None or after > size
      start = max(0, size - ACCESS_LOG_TAIL) if fresh else after
      f.seek(start)
      data = f.read(ACCESS_LOG_TAIL)
  except OSError:
    return [], 0
  if fresh and start:
    cut = data.find(b"\n") + 1
    data, start = data[cut:], start + cut
  # A line longer than one read is skipped, or the reader would never get past it.
  whole = data.rfind(b"\n") + 1 or (len(data) if len(data) == ACCESS_LOG_TAIL else 0)
  rows = []
  for line in data[:whole].splitlines():
    try:
      entry = json.loads(line)
    except ValueError:
      continue
    # The admin page's own requests would fill the log it is showing.
    if entry.get("entryPointName") == "admin":
      continue
    rows.append(
      {
        "time": entry.get("StartUTC", ""),
        "address": entry.get("ClientHost", ""),
        "host": entry.get("RequestHost", ""),
        "method": entry.get("RequestMethod", ""),
        # A query can carry a sign-in code.
        "path": str(entry.get("RequestPath", "")).split("?")[0],
        "status": entry.get("DownstreamStatus", 0),
        "ms": round(entry.get("Duration", 0) / 1e6),
      }
    )
  return rows, start + whole


@admin.get("/admin/status/requests")
async def admin_requests(after: int | None = Query(None, ge=0)):
  rows, at = _requests(after)
  return {"rows": rows, "next": at}


# Set where a sign-in may have ended, so the sweep runs before its minute is up.
sign_ins_ended = asyncio.Event()
SWEEP_SECONDS = 60


async def _end_app_sessions():
  """Ends the app sessions of every browser no longer linked to its app's host."""
  while True:
    sign_ins_ended.clear()
    try:
      await sweep()
    except Exception:
      log.exception("Could not end app sessions")
    try:
      await asyncio.wait_for(sign_ins_ended.wait(), SWEEP_SECONDS)
    except TimeoutError:
      pass


_end_failed: set[str] = set()


async def _sweep_app(app_id, rows):
  for row in rows:
    asid = row["id"]
    async with _app_session_lock(app_id):
      if not db.unlinked_app_session(asid):
        continue
      # Asked of the app's host even with its routes gone: the app session is
      # still there. One nobody can end goes when the admin removes the app here.
      try:
        await apps.end_sign_in(app_id, asid)
      except RuntimeError as e:
        # Tried again every pass, said once.
        if asid not in _end_failed:
          log.warning("Could not end an app session of %s yet: %s", app_id, e)
        _end_failed.add(asid)
        break
      _end_failed.discard(asid)
      db.delete_app_session(asid)


async def sweep():
  db.end_dead_visitor_sessions()
  by_app: dict[str, list] = {}
  for row in db.unlinked_app_sessions():
    by_app.setdefault(row["app"], []).append(row)
  if by_app:
    await asyncio.gather(*(_sweep_app(app_id, rows) for app_id, rows in by_app.items()))


async def _trim_access_log():
  """Traefik never rotates its access log; it appends, so emptying it is safe."""
  while True:
    try:
      if ACCESS_LOG.stat().st_size > ACCESS_LOG_BYTES:
        os.truncate(ACCESS_LOG, 0)
    except OSError:
      pass
    await asyncio.sleep(60)


class RouteGroup(NamedTuple):
  title: str
  note: str
  empty: str
  # (app, its access, how many passcodes and grants let visitors in)
  apps: list[tuple[apps.App, str, int]]


def _route_groups(loaded_apps, access, counts) -> list[RouteGroup]:
  """The routed apps by who made their routes: kelso, each token, then this page."""
  by_maker: dict[str, list] = {}
  for app in sorted(loaded_apps.values(), key=lambda a: a.name):
    row = (app, access.get(app.id, "pass"), counts.get(app.id, 0))
    by_maker.setdefault(app.makers, []).append(row)
  groups = []
  addresses = {token["name"]: token["address"] for token in db.tokens()}
  for name in sorted(
    set(addresses) | set(by_maker) - {"admin"}, key=lambda n: (n != "kelso", n)
  ):
    if name not in addresses:
      note = "This token was deleted. Its routes stay until you remove them."
    elif addresses[name] == db.THIS_HOST:
      note = "Apps on this host, routed by its kelso"
    elif addresses[name]:
      note = f"Apps on {addresses[name]}, routed by its kelso"
    else:
      note = "Routes a program made with this token"
    groups.append(
      RouteGroup(name, note, "No routes made with this token.", by_maker.get(name, []))
    )
  groups.append(
    RouteGroup(
      "Added here",
      "Routes to other hosts, added on this page",
      "None yet. Add route makes one.",
      by_maker.get("admin", []),
    )
  )
  return groups


def _routes_page(request, error="", status=200):
  loaded_apps = apps.loaded()
  access = db.all_access()
  passcodes, grants = db.passcode_counts(), db.grant_counts()
  counts = {
    app: passcodes.get(app, 0) + grants.get(app, 0) for app in passcodes | grants
  }
  return _admin(
    request,
    "routes.html",
    status,
    title="Routes",
    here="/admin/routes",
    error=error,
    groups=_route_groups(loaded_apps, access, counts),
    routed=len(loaded_apps),
    left=sorted((set(access) | set(counts)) - set(loaded_apps)),
    auth_host=apps.auth_host(),
  )


@admin.get("/admin/routes")
async def admin_routes(request: Request):
  return _routes_page(request)


def _new_route_page(request, error="", status=200, form=None):
  return _admin(
    request,
    "route_new.html",
    status,
    title="Add a route",
    back="/admin/routes",
    error=error,
    form=form or {},
  )


@admin.get("/admin/routes/new")
async def admin_new_route(request: Request):
  return _new_route_page(request)


def _domain_accounts_page(request, error="", status=200, add=None):
  return _admin(
    request,
    "domain_accounts.html",
    status,
    title="Domain accounts",
    here=ACCOUNTS,
    error=error,
    rows=db.domain_accounts(),
    add=add,
  )


@admin.get(ACCOUNTS)
async def admin_domain_accounts(request: Request):
  return _domain_accounts_page(request)


def _domain_account_page(request, aid, error="", status=200, new_password=""):
  domain_account = db.domain_account(aid)
  if not domain_account:
    return _domain_accounts_page(request, "That domain account no longer exists.", 404)
  loaded_apps = apps.loaded()
  access = db.all_access()
  grants = db.grants_of(aid)
  have = {g["app"] for g in grants}
  return _admin(
    request,
    "domain_account.html",
    status,
    title=domain_account["username"],
    here=ACCOUNTS,
    back=ACCOUNTS,
    error=error,
    domain_account=domain_account,
    # (the grant, its app if still routed, that app's access)
    grants=[
      (g, loaded_apps.get(g["app"]), access.get(g["app"], "pass")) for g in grants
    ],
    ungranted=sorted(
      (a for a in loaded_apps.values() if a.id not in have), key=lambda a: a.name
    ),
    browsers=db.domain_account_sessions(aid),
    new_password=new_password,
  )


# A just-made secret, by admin session and the page that shows it, once.
shown_once: dict[tuple[str, str], str] = {}


def _show_once(request, where, secret):
  """Sends the admin to the page `where`, which shows this secret the one time."""
  shown_once[(request.cookies.get(ADMIN_COOKIE, ""), where)] = secret
  return _done(where)


def _shown_once(request):
  key = (request.cookies.get(ADMIN_COOKIE, ""), request.url.path)
  return shown_once.pop(key, "")


@admin.get(ACCOUNTS + "/{aid}")
async def admin_domain_account(request: Request, aid: int):
  return _domain_account_page(request, aid, new_password=_shown_once(request))


def _did(what, aid, *more):
  """One log line for something the admin did to a domain account."""
  found = db.domain_account(aid)
  name = found["username"] if found else aid
  log.info("admin %s domain_account=%s%s", what, name, "".join(f" {m}" for m in more))


@admin.post(ACCOUNTS)
async def add_domain_account(
  request: Request, username: str = Form(""), name: str = Form("")
):
  username, name = username.strip().lower(), name.strip()
  password = secrets.token_urlsafe(9)
  try:
    if not USERNAME.fullmatch(username):
      raise ValueError(
        "A username is up to 32 lowercase letters, digits, dots, dashes or _."
      )
    aid = await db.add_domain_account(username, name[:100], password)
  except ValueError as e:
    form = {"username": username, "name": name}
    return _domain_accounts_page(request, str(e), 400, add=form)
  _did("added", aid)
  return _show_once(request, f"{ACCOUNTS}/{aid}", password)


@admin.post(ACCOUNTS + "/{aid}/password")
async def reset_password(request: Request, aid: int):
  """Gives a domain account a made-up password, shown once, and ends its sessions."""
  if not db.domain_account(aid):
    return _domain_account_page(request, aid)
  password = secrets.token_urlsafe(9)
  await db.set_password(aid, password)
  _did("reset the password of", aid)
  return _show_once(request, f"{ACCOUNTS}/{aid}", password)


@admin.post(ACCOUNTS + "/{aid}/active")
async def set_active(aid: int, active: int = Form(), back: str = Form("")):
  db.set_active(aid, bool(active))
  _did("activated" if active else "deactivated", aid)
  return _done(back if back == f"{ACCOUNTS}/{aid}" else ACCOUNTS)


@admin.post(ACCOUNTS + "/{aid}/end")
async def end_domain_account_sessions(aid: int):
  db.end_domain_account_sessions(aid)
  _did("ended the sessions of", aid)
  return _done(f"{ACCOUNTS}/{aid}")


@admin.post(ACCOUNTS + "/{aid}/delete")
async def delete_domain_account(aid: int):
  _did("deleted", aid)
  db.delete_domain_account(aid)
  return _done(ACCOUNTS)


@admin.post("/admin/grants")
async def add_grant(
  request: Request,
  domain_account: int = Form(),
  app: str = Form(""),
  account: str = Form(""),
):
  found = apps.loaded().get(app)
  account = account.strip() or None
  try:
    if not db.domain_account(domain_account):
      raise ValueError("That domain account no longer exists.")
    if not found:
      raise ValueError(f"{app} is not routed through this gateway.")
    _check_app_account(found, account)
  except ValueError as e:
    return _domain_account_page(request, domain_account, str(e), 400)
  db.put_grant(domain_account, app, account)
  _did("granted", domain_account, f"app={app}", f"account={account or '-'}")
  return _done(f"{ACCOUNTS}/{domain_account}")


@admin.post("/admin/grants/delete")
async def delete_grant(domain_account: int = Form(), app: str = Form()):
  db.delete_grant(domain_account, app)
  _did("took a grant from", domain_account, f"app={app}")
  return _done(f"{ACCOUNTS}/{domain_account}")


def _passcodes_page(request, error="", status=200, add=None):
  loaded_apps = apps.loaded()
  access = db.all_access()
  counts = db.passcode_sign_in_counts()
  passcodes = db.passcodes()
  rows = [
    (row, loaded_apps.get(row["app"]), access.get(row["app"]), counts.get(row["id"], 0))
    for row in passcodes
  ]
  rows.sort(key=lambda r: (r[1].name if r[1] else r[0]["app"], r[0]["name"]))
  return _admin(
    request,
    "passcodes.html",
    status,
    title="Passcodes",
    here="/admin/passcodes",
    error=error,
    rows=rows,
    apps=sorted(loaded_apps.values(), key=lambda a: a.name),
    per_app=db.passcode_counts(),
    rate=db.settings["attempts_per_minute_global"],
    add=add,
  )


@admin.get("/admin/passcodes")
async def admin_passcodes(request: Request, add: str | None = None):
  return _passcodes_page(request, add=None if add is None else {"app": add})


def _done(to):
  return RedirectResponse(to, status_code=303)


def _check_app_account(app, account):
  """Raises ValueError unless the gateway can sign a visitor in to the app as this account."""
  if account and not app.signs_in_as_account:
    raise ValueError(
      f"{app.name} cannot sign anyone in as an account, only pass through."
    )
  if account and app.accounts and account not in app.accounts:
    raise ValueError(f"{app.name} has no account named {account}.")


def _check_passcode(value):
  if len(value) < 6 or not value.isprintable():
    raise ValueError("A passcode needs at least 6 printable characters.")


@admin.post("/admin/access")
async def set_access(request: Request):
  """Applies each `access.<app id>` field that changed; set_access signs visitors out."""
  form = await request.form()
  loaded_apps = apps.loaded()
  wanted = {
    key.removeprefix("access."): value
    for key, value in form.items()
    if key.startswith("access.")
  }
  for app, value in wanted.items():
    if app not in loaded_apps:
      return _routes_page(request, f"{app} is not routed through this gateway.", 400)
    if value not in ("pass", "passcode"):
      return _routes_page(
        request, f"{value} is not an access; it is pass or passcode.", 400
      )
  now = db.all_access()
  for app, value in wanted.items():
    if now.get(app, "pass") != value:
      db.set_access(app, value)
  apps.write_traefik(db.all_access())
  return _done("/admin/routes")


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
      raise ValueError(f"{app} is not routed through this gateway.")
    if not name.strip():
      raise ValueError("A passcode needs a name.")
    _check_passcode(passcode)
    _check_app_account(found, account)
    await db.add_passcode(app, name.strip(), passcode, account)
  except ValueError as e:
    form = {"app": app, "name": name, "account": account or ""}
    return _passcodes_page(request, str(e), 400, add=form)
  return _done("/admin/passcodes")


@admin.post("/admin/passcodes/{pid}/change")
async def change_passcode(request: Request, pid: int, passcode: str = Form("")):
  try:
    _check_passcode(passcode)
    await db.change_passcode(pid, passcode)
  except ValueError as e:
    return _passcodes_page(request, str(e), 400)
  return _done("/admin/passcodes")


@admin.post("/admin/passcodes/{pid}/delete")
async def delete_passcode(pid: int):
  db.delete_passcode(pid)
  return _done("/admin/passcodes")


@admin.post("/admin/passcodes/{pid}/end")
async def end_passcode_sign_ins(pid: int):
  db.end_passcode_sign_ins(pid)
  return _done("/admin/passcodes")


@admin.post("/admin/sessions/{sid}/end")
async def end_session(sid: int):
  _end_session(sid)
  return _done("/admin/status")


@admin.post("/admin/apps/delete")
async def forget_app(app: str = Form()):
  if app not in apps.loaded():
    db.forget_app(app)
    apps.write_traefik(db.all_access())
  return _done("/admin/routes")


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
    form = {"subdomain": subdomain, "address": address, "port": port, "scheme": scheme}
    return _new_route_page(request, str(e), 400, form)
  db.put_route(sub, apps.OWN + sub, apps.DOMAIN, address, port, scheme, None, "admin")
  apps.write_traefik(db.all_access())
  return _done("/admin/routes")


@admin.post("/admin/routes/delete")
async def delete_routes(app: str = Form()):
  """Removes every route an app has here. One added on this page goes entirely."""
  for row in db.app_routes(app):
    db.delete_route(row["subdomain"])
  if app.startswith(apps.OWN):
    db.forget_app(app)
  apps.clear_sign_in_cache(app)
  apps.write_traefik(db.all_access())
  return _done("/admin/routes")


def _settings_page(request, error="", status=200, new_key=""):
  return _admin(
    request,
    "settings.html",
    status,
    title="Settings",
    here="/admin/settings",
    error=error,
    settings=db.settings,
    auth_host=apps.auth_host(),
    tokens=db.tokens(),
    new_key=new_key,
  )


@admin.get("/admin/settings")
async def admin_settings(request: Request):
  return _settings_page(request, new_key=_shown_once(request))


TOKEN_NAME = re.compile(r"[A-Za-z0-9._-]{1,40}")


@admin.post("/admin/tokens")
async def add_token(request: Request, name: str = Form(""), address: str = Form("")):
  name, address = name.strip(), address.strip()
  try:
    if not TOKEN_NAME.fullmatch(name):
      raise ValueError("A token's name is up to 40 letters, digits, dots, dashes or _.")
    if address:
      await asyncio.to_thread(apps.host_apps, address)
    key = db.add_token(name, address)
  except (ValueError, RuntimeError) as e:
    return _settings_page(request, str(e), 400)
  log.info("token added name=%s address=%s", name, address)
  return _show_once(request, "/admin/settings", key)


@admin.post("/admin/tokens/{tid}/delete")
async def delete_token(tid: str):
  db.delete_token(tid)
  return _done("/admin/settings")


@admin.post("/admin/settings")
async def set_settings(request: Request):
  form = await request.form()
  numbers = [name for name, value in db.DEFAULTS.items() if isinstance(value, int)]
  try:
    values = {name: int(form.get(name) or 0) for name in numbers}
    if min(values.values()) < 1:
      raise ValueError
  except ValueError:
    return _settings_page(request, "Each is a number, 1 or more.", 400)
  values["welcome"] = str(form.get("welcome") or "").strip()[:100]
  for name, value in values.items():
    db.set_setting(name, value)
  return _done("/admin/settings")


async def main():
  logging.basicConfig(level=logging.INFO, format="%(message)s")
  db.connect()
  db.set_host_token(API_TOKEN)
  db.end_admin_sessions()
  apps.write_traefik(db.all_access())
  plain = uvicorn.Config(visitor, host="0.0.0.0", port=8000, log_level="warning")
  behind = uvicorn.Config(admin, host="0.0.0.0", port=8001, log_level="warning")
  await asyncio.gather(
    uvicorn.Server(plain).serve(),
    uvicorn.Server(behind).serve(),
    _trim_access_log(),
    _end_app_sessions(),
  )


if __name__ == "__main__":
  # asyncio.run would use the stock loop; uvicorn only picks uvloop when it
  # starts the loop itself.
  uvloop.run(main())
