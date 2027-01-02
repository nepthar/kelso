import asyncio
import hmac
import logging
import math
import secrets
import sqlite3
import time
from typing import NamedTuple
from urllib.parse import urlencode, urlsplit

import check
import db
import frontend
import metrics
import pyotp
import segno
import web
from app_sessions import Link
from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from policy import (
  Allow,
  AuthRequest,
  Deny,
  Grant,
  GrantKey,
  HostPolicy,
  Level,
  Network,
  decide,
)
from presentation import STATIC
from throttle import SIGN_IN, Kind, LockedDown

import apps

log = logging.getLogger("kelso.gw")


NOT_SERVED = Deny(403, "Access denied.")
# How long an app may take to sign a visitor in.
SIGN_IN_SECONDS = 5
CHALLENGE_SECONDS = 300
MAX_CHALLENGES = 64
BAD_REQUEST = Deny(400, "Invalid address.")

DOMAIN_SIGN_IN = "Signing in with a domain account"
TOO_SHORT = f"A password needs at least {web.PASSWORD_LENGTH} characters."
# The same for a link that expired, was used or never was.
DEAD_LINK = (
  "This link does not work. A link to set a password works once, for 24 hours. "
  "Ask whoever runs this gateway for a new one."
)
SAVED = {
  "totp": "Authenticator saved. Use the next code to sign in over the internet.",
  "profile": "Saved.",
  "password": "Password changed. Your other browsers were signed out.",
  "new-password": "Password saved. Sign in with it.",
}


class SignInExpired(Exception):
  pass


class PendingSignIn(NamedTuple):
  expires: float
  account: sqlite3.Row
  app: str
  ret: str
  state: str


class AppLink(NamedTuple):
  route: str
  host: str
  url: str
  app_account: str | None


class AppCard(NamedTuple):
  app: apps.App
  # None when no route stands out; then `others` holds every choice.
  opens: AppLink | None
  others: list[AppLink]


def app_card(app: apps.App, browses) -> AppCard | None:
  links = []
  for route in app.routes.values():
    p = browses(app.id, route.host)
    if not p:
      continue
    launch = p.app_account and route.sign_in.starts_app_sessions
    url = f"{apps.origin(route.host)}/{'.kelso/open' if launch else ''}"
    links.append(AppLink(route.name, route.host, url, p.app_account))
  if not links:
    return None
  only = links[0] if len(links) == 1 else None
  opens = next((link for link in links if link.route == "main"), only)
  return AppCard(app, opens, [link for link in links if link is not opens])


def _navigating(request: Request) -> bool:
  h = request.headers
  if h.get("x-forwarded-method", "GET").upper() not in ("GET", "HEAD"):
    return False
  return "text/html" in h.get("accept", "") or h.get("sec-fetch-mode") == "navigate"


def build_visitor(gw) -> FastAPI:
  app_web = gw.web
  store = gw.store
  routes = gw.routes
  kelsod = gw.kelsod
  sessions = gw.sessions
  throttle = gw.throttle
  lockdowns = gw.lockdowns
  checks = gw.checks
  policy = gw.policy

  def _network(request) -> Network:
    return Network.LAN if web.from_lan(request) else Network.INTERNET

  # A page on the sign-in host or under /.kelso/ meets a host no one can enter.
  def _closed(request, app, host) -> Response | None:
    hp = policy.host(host)
    if not hp or hp.app.id != app.id or not hp.open_on(_network(request)):
      return app_web.message(request, NOT_SERVED.message, NOT_SERVED.code)
    if left := _lockdown_left(request, app.id):
      return _locked_down(request, app.name, left)
    return None

  # What opens an ordinary page of the app for this account, if anything does.
  def _browses(request, app_id, host, account) -> Grant | None:
    if _lockdown_left(request, app_id):
      return None
    return policy.browses(app_id, host, _network(request), account)

  setup_tokens = Fernet(Fernet.generate_key())
  codes: dict[str, dict] = {}
  challenges: dict[str, PendingSignIn] = {}

  visitor = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
  visitor.mount("/.kelso/static", StaticFiles(directory=STATIC), name="static")
  visitor.get("/.kelso/stripes.css")(app_web.stripes_response)
  app_web.templates.env.globals["home_url"] = lambda: (
    f"{apps.origin(gw.auth_host)}/" if gw.auth_host else ""
  )

  # The frontend sends only /.kelso/ on an app's host here.
  @visitor.middleware("http")
  async def closed_hosts(request: Request, call_next):
    # The page that refuses a visitor needs its styles too.
    if (
      request.url.path.startswith("/.kelso/static/")
      or request.url.path == "/.kelso/stripes.css"
    ):
      return await call_next(request)
    host = apps.norm_host(request.url.hostname)
    app = routes.by_host(host)
    if app and (refusal := _closed(request, app, host)):
      return refusal
    return await call_next(request)

  def _is_auth_host(request: Request) -> bool:
    return app_web.dev_mode or (
      bool(gw.auth_host) and apps.norm_host(request.url.hostname) == gw.auth_host
    )

  def _not_our_form(request: Request):
    if not _is_auth_host(request):
      return Response(status_code=404)
    if not app_web.same_origin(request, apps.origin(gw.auth_host)):
      return app_web.message(request, "This form was sent from another site.", 403)
    return None

  def _return_host(request, app: apps.App, ret: str) -> str | None:
    # urlsplit drops some of these without a word; the browser gets ret as it is.
    if not ret.isprintable() or ret != ret.strip():
      return None
    try:
      parts = urlsplit(ret)
    except ValueError:
      return None
    host = parts.netloc.lower()
    ok = host in app.hosts and parts.scheme == "https" and parts.path.startswith("/")
    # An app's login page may follow it, and read //x as another site.
    ok = ok and not apps.unclear(parts.path)
    if not ok or not store.signs_in(host):
      return None
    if not web.from_lan(request):
      hp = policy.host(host)
      if not hp or not hp.offered:
        return None
    return host

  def _home_hint(response, signed_in):
    if not store.sign_in_domain:
      return
    response.set_cookie(
      web.HOME_HINT,
      "1" if signed_in else "",
      domain=store.sign_in_domain,
      max_age=web.COOKIE_MAX_AGE if signed_in else 0,
      secure=True,
      httponly=True,
      samesite="lax",
    )

  def _to_sign_in(
    request: Request, app: apps.App, ret: str, *, passive=False
  ) -> RedirectResponse:
    state = request.cookies.get(app_web.state_cookie) or secrets.token_urlsafe(24)
    query = urlencode({"app": app.id, "return": ret, "state": db.digest(state)})
    if passive:
      query += "&passive=1"
    url = f"{apps.origin(gw.auth_host)}/sign-in?{query}"
    response = RedirectResponse(url, status_code=302)
    web.set_cookie(response, app_web.state_cookie, state, web.STATE_SECONDS)
    return response

  def _send_to_app(request: Request, session, app: apps.App, ret: str, state: str):
    host = _return_host(request, app, ret)
    if not host:
      # The route may have changed while a password was checked.
      return app_web.message(request, "This sign-in link is not valid.", 400)
    if refusal := _closed(request, app, host):
      return refusal
    if not _browses(request, app.id, host, session["domain_account_id"]):
      return _unauthorized(request, session)
    now = time.time()
    for code in [c for c, entry in codes.items() if entry["expires"] < now]:
      del codes[code]
    code = secrets.token_urlsafe(24)
    codes[code] = {
      "session": session["id"],
      "cookie_hash": session["cookie_hash"],
      "app": app.id,
      "host": host,
      "state": state,
      "expires": now + web.CODE_SECONDS,
    }
    query = urlencode({"code": code, "return": ret})
    url = f"{apps.origin(host)}/.kelso/callback?{query}"
    return RedirectResponse(url, status_code=303)

  def _visitor_session(request: Request):
    return store.visitor_session(request.cookies.get(app_web.visitor_cookie))

  def _own_link(request: Request):
    host = apps.norm_host(request.url.hostname)
    app = routes.by_host(host)
    link = app and store.host_link(request.cookies.get(app_web.host_cookie))
    ok = link and link["host"] == host and link["app"] == app.id
    return (link if ok else None), app

  # ---- The hot path: every request to every app -------------------------------
  #
  # HTTP -> HostPolicy and AuthRequest -> Allow or Deny -> HTTP. Who may open what
  # is only ever decided in policy.py.
  #
  # An answer marked `guess` counts toward a lockdown. Each address may also make
  # only so many: _limit_login counts app logins, _check_token refused tokens.

  @visitor.get("/forward-auth")
  async def forward_auth(request: Request):
    if apps.norm_host(request.url.hostname) != "main":
      return Response(status_code=404)

    if apps.unclear(_uri(request)):
      return _respond(request, None, None, BAD_REQUEST)

    hp = policy.host(apps.norm_host(request.headers.get("x-forwarded-host", "")))
    if hp is None:
      return _respond(request, None, None, NOT_SERVED)

    if left := _lockdown_left(request, hp.app.id):
      return _locked_down(request, hp.app.name, left, page=_navigating(request))

    r = _auth_request(request, hp)
    answer = decide(hp, r)
    if (
      isinstance(answer, Allow)
      and r.web_navigating
      and r.who.visitor is None
      and not r.has_token
      and hp.route.sign_in.sends_headers
      and r.who.network in hp.identifies
      and (grant := hp.grant_for(r.who))
      and grant.level is Level.PASS
      and request.cookies.get(web.HOME_HINT) == "1"
    ):
      back = f"{apps.origin(hp.host)}/{_uri(request).lstrip('/')}"
      return _to_sign_in(request, hp.app, back, passive=True)
    match answer:
      case Allow(check_token=True):
        answer = await _check_token(request, hp, answer)
      case Allow(sign_in_as=str()):
        answer = await _sign_in(request, hp, r.who.visitor, answer)
      case Allow(guess=True):
        answer = _limit_login(request, hp, answer)

    # Mark app logins for the Auth Log. The frontend records them, because only it
    # sees whether the app accepted the password.
    response = _respond(request, hp, r, answer)
    method = request.headers.get("x-forwarded-method")
    if r.path is apps.PathKind.LOGIN and method not in ("OPTIONS", "HEAD"):
      response.headers[frontend.LOGIN_HEADER] = "1"

    return response

  def _uri(request) -> str:
    return request.headers.get("x-forwarded-uri") or "/"

  def _tokens(request, hp: HostPolicy) -> tuple[check.Token, ...]:
    """App tokens the route knows how to check."""
    spec = hp.route.sign_in.check
    return check.tokens_of(spec, request.headers, _uri(request)) if spec else ()

  def _auth_request(request, hp: HostPolicy) -> AuthRequest:
    h, uri = request.headers, _uri(request)
    app, host = hp.app.id, hp.host
    navigating = _navigating(request)
    token, cookies = web.parse_cookies(
      "; ".join(h.getlist("cookie")), app_web.host_cookie, app_web.our_cookies
    )
    link = store.auth_lookup(token, app, host, navigating=navigating)
    who = GrantKey(_network(request), link.account if link else None)
    grant = hp.grant_for(who)
    # With no grant there is no identity to have changed: a browser whose grant is
    # gone for now keeps what it holds, rather than being told to wipe it.
    linked = bool(link) and (not grant or link.app_account == grant.app_account)
    # A browser linked as someone else holds nothing of the current identity's.
    session = link.session if linked else None
    return AuthRequest(
      path=hp.path_kind(uri),
      who=who,
      linked=linked,
      has_token=bool(_tokens(request, hp)),
      foreign_credentials=not sessions.owns_credentials(
        app, host, session, h, uri, cookies
      ),
      web_navigating=navigating,
      cookies=cookies,
    )

  def _app_refused(request, app, host, account: int, app_account, problem) -> None:
    """For the operator alone: the visitor's page never says why."""
    # Deleted, perhaps, while the app answered.
    if person := store.domain_account(account):
      address, name = web.client_address(request), person["username"]
      gw.metrics.app_refusal(
        problem,
        address,
        app.id,
        host,
        name,
        app_account,
        request.headers.get(frontend.SOURCE_HEADER),
      )

  async def _sign_in(request, hp, account: int, allow: Allow) -> Allow | Deny:
    """Add the headers that sign the visitor in to the app."""

    def refused(problem):
      _app_refused(request, hp.app, hp.host, account, allow.sign_in_as, problem)

    try:
      async with asyncio.timeout(SIGN_IN_SECONDS):
        started = await kelsod.start_sign_in(hp.app.id, hp.route.name, allow.sign_in_as)
    except TimeoutError:
      log.error("%s took over %ss to sign a visitor in", hp.app.id, SIGN_IN_SECONDS)
      refused(RuntimeError(f"no answer in {SIGN_IN_SECONDS} seconds"))
      return Deny(504, "Sign-in took too long. Try again.")
    except apps.Refused as e:
      log.info("%s refused a visitor: %s", hp.app.id, e)
      refused(e)
      return Deny(403, "Could not sign you in.")
    except RuntimeError as e:
      log.error("Could not sign a visitor in to %s: %s", hp.app.id, e)
      refused(e)
      return Deny(502, "Could not sign you in.")
    allow.headers |= started["headers"]
    return allow

  def _limit_login(request, hp, allow: Allow) -> Allow | Deny:
    """Count an attempt at the app's own login, right or wrong."""
    if wait := throttle.count(Kind.LOGIN, web.throttle_key(request)):
      return _too_many(hp, wait)
    return allow

  def _too_many(hp, wait: int) -> Deny:
    _throttled(hp.app.name)
    text = f"Too many attempts. Try again in {wait} seconds."
    return Deny(429, text, retry_after=wait)

  async def _check_token(request, hp, allow: Allow) -> Allow | Deny:
    """Ask the app whether it accepts the token carried."""
    route = hp.route
    asked = (route.upstream, route.host, route.sign_in.check.path, _tokens(request, hp))
    valid = checks.known(checks.key(*asked))
    if valid is None:
      # Only a token the app refuses counts: a client's own never locks it out.
      limit = Kind.LOGIN, web.throttle_key(request)
      try:
        valid = await checks.ask(
          *asked,
          wait=lambda: throttle.wait(*limit),
          fail=lambda: throttle.fail(*limit),
        )
      except check.TooMany as e:
        return _too_many(hp, e.wait)
      except check.Busy:
        return Deny(503, "Try again later.", retry_after=1)
      except RuntimeError as e:
        log.warning("Could not check a token with %s: %s", hp.app.id, e)
        return Deny(502, "Service unavailable.")
    if not valid:
      return Deny(401, "Invalid token.", guess=True)
    agent = request.headers.get("user-agent", "")
    checks.passed(route.host, web.client_address(request), agent)
    return allow

  def _respond(request, hp, r, answer: Allow | Deny) -> Response:
    navigating = _navigating(request)
    match answer:
      case Allow(headers):
        response = Response(status_code=200, headers=headers)
      case Deny(sign_in=True) if navigating:
        back = f"{apps.origin(hp.host)}/{_uri(request).lstrip('/')}"
        response = _to_sign_in(request, hp.app, back)
      case Deny(code, message) if navigating:
        response = app_web.message(request, message, code)
      case Deny(code):
        # No body: some TV apps crash on one where they expect the app's.
        response = Response(status_code=code)
    match answer:
      case Deny(retry_after=int(seconds)):
        response.headers["Retry-After"] = str(seconds)
    if answer.guess:
      _guess(response)
    if r and r.foreign_credentials:
      response.headers["Clear-Site-Data"] = '"storage"'
    return response

  def _guess(response: Response) -> Response:
    response.headers[frontend.COUNT_HEADER] = "1"
    return response

  def _lockdown_left(request, key: str) -> int:
    if web.from_lan(request):
      return 0
    return lockdowns.left(key)

  def _guard(request, *locks: tuple[str, str]) -> None:
    for key, name in locks:
      if left := _lockdown_left(request, key):
        raise LockedDown(name, left)

  def _locked_down(request, name: str, left: int, *, page: bool = True):
    _throttled(name)
    headers = {"Retry-After": str(left), frontend.COUNT_HEADER: "0"}
    if not page:
      return Response(status_code=429, headers=headers)
    minutes = math.ceil(left / 60)
    text = f"Try again in {minutes} minute{'' if minutes == 1 else 's'}."
    response = app_web.message(request, text, 429)
    response.headers.update(headers)
    return response

  def _throttled(name: str) -> None:
    gw.metrics.throttle(metrics.DOMAIN_SIGN_IN if name == DOMAIN_SIGN_IN else name)

  def _app_sign_in_page(request, app, ret, state, status=200, error=""):
    host = urlsplit(ret).netloc.lower()
    hp = policy.host(host)
    if not hp or _network(request) not in hp.sign_in_helps:
      return app_web.message(request, NOT_SERVED.message, NOT_SERVED.code)
    return app_web.page(
      request,
      "sign_in.html",
      status,
      app=app,
      host=host,
      ret=ret,
      state=state,
      error=error,
      domain=store.sign_in_domain,
    )

  def _unauthorized(request, session):
    return app_web.page(
      request,
      "unauthorized.html",
      403,
      username=session["username"],
      can_sign_out=_is_auth_host(request),
    )

  @visitor.get("/sign-in")
  async def sign_in_page(
    request: Request,
    app: str = "",
    ret: str = Query("", alias="return"),
    state: str = "",
    passive: bool = False,
  ):
    if not _is_auth_host(request):
      return Response(status_code=404)
    found = routes.loaded().get(app)
    if not found or not (host := _return_host(request, found, ret)):
      return app_web.message(request, "This sign-in link is not valid.", 400)
    if refusal := _closed(request, found, host):
      return refusal
    session = _visitor_session(request)
    if not session:
      if passive and _browses(request, found.id, host, None):
        response = RedirectResponse(ret, status_code=303)
        _home_hint(response, False)
        return response
      return _app_sign_in_page(request, found, ret, state)
    return _send_to_app(request, session, found, ret, state)

  @visitor.get("/.kelso/callback")
  async def callback(
    request: Request, code: str = "", ret: str = Query("", alias="return")
  ):
    host = apps.norm_host(request.url.hostname)
    app = routes.by_host(host)
    if not app:
      return Response(status_code=404)
    entry = codes.pop(code, None)
    good = (
      entry
      and entry["expires"] >= time.time()
      and entry["host"] == host
      and entry["app"] == app.id
    )
    # Binds the code to the browser that was sent to sign in.
    state = request.cookies.get(app_web.state_cookie)
    good = (
      good and bool(state) and hmac.compare_digest(entry["state"], db.digest(state))
    )
    # The session can end between the sign-in and this request.
    session = good and store.visitor_session_by_id(entry["session"])
    if session and not hmac.compare_digest(
      session["cookie_hash"], entry["cookie_hash"]
    ):
      session = None
    if not session:
      back = ret if _return_host(request, app, ret) == host else f"{apps.origin(host)}/"
      return _to_sign_in(request, app, back)
    if _return_host(request, app, ret) != host:
      return app_web.message(request, "This sign-in link is not valid.", 400)

    def current():
      if routes.by_host(host) is not app:
        return None
      return _browses(request, app.id, host, session["domain_account_id"])

    p = current()
    if not p:
      return _unauthorized(request, session)
    outcome = await sessions.link(app, host, session, p, ret, current)
    if outcome.kind in (Link.REFUSED, Link.ERROR):
      account = session["domain_account_id"]
      _app_refused(request, app, host, account, p.app_account, outcome.problem)
      status = 403 if outcome.kind is Link.REFUSED else 502
      return app_web.message(request, "Could not sign you in.", status)
    if outcome.kind is Link.SIGN_IN_AGAIN:
      return _to_sign_in(request, app, ret)
    response = RedirectResponse(outcome.landing, status_code=302)
    web.set_cookie(response, app_web.host_cookie, outcome.token)
    if not p.app_account and app.routes[host].sign_in.sends_headers:
      return response
    cookies = outcome.cookies or {}
    for name in request.cookies:
      if name not in (app_web.host_cookie, web.HOME_HINT) and name not in cookies:
        response.delete_cookie(name, path="/", secure=True)
    # Not "cookies": that clears the whole domain's, the sign-in host's included.
    response.headers["Clear-Site-Data"] = '"storage"'
    for name, value in cookies.items():
      # Not set_cookie: it would quote a value holding / or =.
      # Not HttpOnly: the app's own script may read it.
      response.headers.append(
        "set-cookie",
        f"{name}={value}; Max-Age={web.COOKIE_MAX_AGE}; Path=/; SameSite=lax; Secure",
      )
    return response

  @visitor.get("/.kelso/open")
  async def open_app(request: Request):
    host = apps.norm_host(request.url.hostname)
    app = routes.by_host(host)
    if (
      not app
      or not store.signs_in(host)
      or not app.routes[host].sign_in.starts_app_sessions
    ):
      return Response(status_code=404)
    return _to_sign_in(request, app, f"{apps.origin(host)}/")

  @visitor.get("/.kelso/handoff")
  async def handoff(request: Request):
    link, app = _own_link(request)
    if not app:
      return Response(status_code=404)
    if not link:
      return RedirectResponse("/", status_code=302)
    return app_web.page(request, "handoff.html", app=app)

  @visitor.get("/.kelso/handoff.json")
  async def handoff_data(request: Request):
    # The page may have been delivered before logout. Redeem only when
    # its script is ready, with a live link and a current personal grant.
    link, app = _own_link(request)
    session = link and store.visitor_session_by_id(link["visitor_session_id"])
    if session:
      p = _browses(request, app.id, link["host"], session["domain_account_id"])
      if p and p.app_account and p.app_account == link["app_account"]:
        data = sessions.take_handoff(link["cookie_hash"])
        if data:
          return JSONResponse(data, headers=web.PAGE_HEADERS)
    return Response(status_code=403, headers=web.PAGE_HEADERS)

  @visitor.get("/.kelso/handoff.js")
  async def handoff_js():
    return FileResponse(STATIC / "js" / "handoff.js", headers=web.PAGE_HEADERS)

  @visitor.get("/icons/{app_id}")
  async def app_icon(request: Request, app_id: str):
    session = _visitor_session(request) if _is_auth_host(request) else None
    app = routes.loaded().get(app_id)
    if not session or not app or not _card(request, session, app):
      return Response(status_code=404)
    return await gw.icon_response(app_id)

  def _card(request, session, app):
    return app_card(
      app,
      lambda aid, host: _browses(request, aid, host, session["domain_account_id"]),
    )

  def _app_cards(request, session) -> list[AppCard]:
    cards = [
      card for app in routes.loaded().values() if (card := _card(request, session, app))
    ]
    return sorted(cards, key=lambda c: (c.app.name, c.app.id))

  def _home(request, error="", status=200):
    session = _visitor_session(request)
    if session:
      return _own_page(request, session, error, status)
    response = app_web.page(
      request,
      "home.html",
      status,
      domain=store.sign_in_domain,
      welcome=store.settings["welcome"],
      error=error,
      saved=SAVED.get(request.query_params.get("saved", ""), ""),
    )
    if request.cookies.get(web.HOME_HINT):
      _home_hint(response, False)
    return response

  def _own_page(request, session, error="", status=200, settings=False, setup=None):
    aid = session["domain_account_id"]
    response = app_web.page(
      request,
      "own.html",
      status,
      settings=settings,
      local=web.from_lan(request),
      setup=setup,
      domain_account=store.domain_account(aid),
      domain=store.sign_in_domain,
      cards=_app_cards(request, session),
      sessions=store.domain_account_sessions(aid),
      this_session=session["id"],
      error=error,
      saved=SAVED.get(request.query_params.get("saved", ""), ""),
    )
    if request.cookies.get(web.HOME_HINT) != "1":
      _home_hint(response, True)
    return response

  @visitor.get("/")
  async def sign_in_home(request: Request):
    if not _is_auth_host(request):
      return Response(status_code=404)
    return _home(request)

  @visitor.get("/settings")
  async def own_settings(request: Request):
    if not _is_auth_host(request):
      return Response(status_code=404)
    session = _visitor_session(request)
    if not session:
      return RedirectResponse("/", status_code=303)
    if "authenticator" in request.query_params and _can_set_totp(request, session):
      return _own_settings(request, session, secret=pyotp.random_base32())
    return _own_page(request, session, settings=True)

  def _can_set_totp(request, session):
    return (
      web.from_lan(request)
      or not store.domain_account(session["domain_account_id"])["enrolled"]
    )

  def _own_settings(request, session, error="", status=200, secret=None):
    if not secret:
      return _own_page(request, session, error, status, settings=True)
    uri = pyotp.TOTP(secret).provisioning_uri(
      session["username"], issuer_name=store.sign_in_domain
    )
    qr = segno.make_qr(uri).svg_inline(scale=4, light="white", omitsize=True)
    token = setup_tokens.encrypt((session["cookie_hash"] + secret).encode()).decode()
    return _own_page(
      request,
      session,
      error,
      status,
      settings=True,
      setup=dict(qr=qr, secret=secret, token=token),
    )

  @visitor.post("/domain-sign-in")
  async def domain_sign_in(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    challenge: str = Form(""),
    code: str = Form(""),
    app: str = Form(""),
    ret: str = Form("", alias="return"),
    state: str = Form(""),
  ):
    if refusal := _not_our_form(request):
      return refusal

    def expired():
      challenges.pop(challenge, None)
      return app_web.message(request, "Sign-in expired. Sign in again.", 401)

    pending = challenges.get(challenge)
    if challenge:
      if not pending or pending.expires <= time.monotonic():
        return expired()
      app, ret, state = pending.app, pending.ret, pending.state
      username = pending.account["username"]
    found = routes.loaded().get(app) if app else None
    host = found and _return_host(request, found, ret)
    if app and not host:
      return app_web.message(request, "This sign-in link is not valid.", 400)
    if found and (refusal := _closed(request, found, host)):
      return refusal
    locks = [(found.id, found.name)] if found else []
    locks.append((SIGN_IN, DOMAIN_SIGN_IN))

    def ask_code(error="", status=200):
      return app_web.page(
        request,
        "authenticator.html",
        status,
        challenge=challenge,
        error=error,
        username=name,
      )

    def again(error, status):
      if challenge:
        return ask_code(error, status)
      if found:
        return _app_sign_in_page(request, found, ret, state, status, error)
      return _home(request, error, status)

    address = web.client_address(request)
    name = username.strip().lower().removesuffix("@" + store.sign_in_domain)
    source = request.headers.get(frontend.SOURCE_HEADER)
    attempt = "domain sign-in %s address=%s domain_account=%s source=%s"

    verified_name = name if pending else None

    async def verify():
      if not pending:
        return await store.check_domain_account(name, password)
      if pending.expires <= time.monotonic() or challenge not in challenges:
        raise SignInExpired
      account = store.unchanged_domain_account(pending.account)
      if not account:
        raise SignInExpired
      if not store.accept_code(account, code.strip()):
        return None
      del challenges[challenge]
      return account

    started = time.monotonic()
    try:
      wait, domain_account = await throttle.check(
        Kind.PASSWORD,
        web.throttle_key(request),
        verify,
        before=lambda: _guard(request, *locks),
      )
    except SignInExpired:
      return expired()
    except LockedDown as e:
      return _locked_down(request, e.name, e.left)
    if wait:
      log.info(attempt, "refused", address, verified_name or "-", source or "-")
      gw.metrics.attempt(
        "domain_account", "refused", address, app or None, verified_name, source=source
      )
      _throttled(DOMAIN_SIGN_IN)
      return again(f"Too many wrong attempts. Try again in {wait} seconds.", 429)
    await web.steady(started)
    # The account can be reset or deactivated during that wait too.
    if pending and not store.unchanged_domain_account(pending.account):
      return expired()
    if not domain_account or (
      not pending and not store.unchanged_domain_account(domain_account)
    ):
      log.info(attempt, "wrong", address, verified_name or "-", source or "-")
      gw.metrics.attempt(
        "domain_account", "wrong", address, app or None, verified_name, source=source
      )
      error = (
        "Wrong or expired authenticator code."
        if challenge
        else "Wrong username or password."
      )
      return _guess(again(error, 401))
    if (
      not challenge and not web.from_lan(request) and domain_account["totp"] is not None
    ):
      now = time.monotonic()
      for key in [k for k, entry in challenges.items() if entry.expires <= now]:
        del challenges[key]
      if len(challenges) >= MAX_CHALLENGES:
        del challenges[next(iter(challenges))]
      if not found:
        ret = state = ""
      challenge = secrets.token_urlsafe(24)
      challenges[challenge] = PendingSignIn(
        now + CHALLENGE_SECONDS, domain_account, app, ret, state
      )
      return ask_code()
    log.info(attempt, "ok", address, name, source or "-")
    gw.metrics.attempt(
      "domain_account", "ok", address, app or None, name, source=source
    )
    if old := _visitor_session(request):
      store.end_visitor_session(old["id"])
    agent = request.headers.get("user-agent", "")
    token, sid = store.new_visitor_session(address, agent, domain_account["id"])
    session = store.visitor_session_by_id(sid)
    if not found:
      response = RedirectResponse("/", status_code=303)
    else:
      response = _send_to_app(request, session, found, ret, state)
    web.set_cookie(response, app_web.visitor_cookie, token)
    _home_hint(response, True)
    return response

  def _own_session(request: Request):
    if refusal := _not_our_form(request):
      return None, refusal
    session = _visitor_session(request)
    if not session:
      return None, RedirectResponse("/", status_code=303)
    return session, None

  @visitor.post("/own/profile")
  async def set_profile(request: Request, name: str = Form(""), email: str = Form("")):
    session, refusal = _own_session(request)
    if refusal:
      return refusal
    name, email = name.strip(), email.strip()
    if len(name) > 100:
      return _own_settings(request, session, "A name is at most 100 characters.", 400)
    if len(email) > 200 or (email and "@" not in email):
      return _own_settings(request, session, "That is not an email address.", 400)
    store.set_profile(session["domain_account_id"], name, email)
    return RedirectResponse("/settings?saved=profile", status_code=303)

  def _replacement_refusal(request, session):
    if not _can_set_totp(request, session):
      return _own_settings(
        request, session, "Replace your authenticator on the local network.", 403
      )

  async def _current_password(request, session, current, secret=None):
    name = session["username"]
    try:
      wait, right = await throttle.check(
        Kind.PASSWORD,
        web.throttle_key(request),
        lambda: store.check_domain_account(name, current),
        before=lambda: _guard(request, (SIGN_IN, DOMAIN_SIGN_IN)),
      )
    except LockedDown as e:
      return _locked_down(request, e.name, e.left)
    if not _visitor_session(request):
      return RedirectResponse("/", status_code=303)
    if secret and (refusal := _replacement_refusal(request, session)):
      return refusal
    if wait:
      _throttled(DOMAIN_SIGN_IN)
      error = f"Too many wrong attempts. Try again in {wait} seconds."
      return _own_settings(request, session, error, 429, secret)
    if not right:
      return _guess(
        _own_settings(request, session, "Wrong current password.", 401, secret)
      )

  @visitor.post("/own/totp")
  async def set_totp(
    request: Request,
    current: str = Form(""),
    token: str = Form(""),
    code: str = Form(""),
  ):
    session, refusal = _own_session(request)
    if refusal:
      return refusal
    if refusal := _replacement_refusal(request, session):
      return refusal
    try:
      data = setup_tokens.decrypt(token.encode(), ttl=600).decode()
    except InvalidToken:
      data = ""
    if not data.startswith(session["cookie_hash"]):
      return _own_settings(request, session, "Start authenticator setup again.", 400)
    secret = data.removeprefix(session["cookie_hash"])
    if refusal := await _current_password(request, session, current, secret):
      return refusal
    step = db.totp_step(secret, code.strip())
    if step is None:
      return _own_settings(
        request,
        session,
        "Enter the current code from your new authenticator.",
        400,
        secret,
      )
    store.set_totp(session["domain_account_id"], secret, step)
    log.info(
      "domain account authenticator set domain_account=%s address=%s source=%s",
      session["username"],
      web.client_address(request),
      request.headers.get(frontend.SOURCE_HEADER, "-"),
    )
    return RedirectResponse("/settings?saved=totp", status_code=303)

  @visitor.post("/own/password")
  async def set_password(
    request: Request, current: str = Form(""), password: str = Form("")
  ):
    session, refusal = _own_session(request)
    if refusal:
      return refusal
    if refusal := await _current_password(request, session, current):
      return refusal
    address, name = web.client_address(request), session["username"]
    if len(password) < web.PASSWORD_LENGTH:
      return _own_settings(request, session, TOO_SHORT, 400)
    aid = session["domain_account_id"]
    if not await store.set_password(aid, password, keep=session):
      return _sign_out(None)
    log.info(
      "domain account password changed domain_account=%s address=%s source=%s",
      name,
      address,
      request.headers.get(frontend.SOURCE_HEADER, "-"),
    )
    return RedirectResponse("/settings?saved=password", status_code=303)

  async def _password_link(request, token: str):
    """Whose password the link sets, or why it cannot."""

    async def find():
      return store.password_link_account(token)

    try:
      wait, account = await throttle.check(
        Kind.PASSWORD,
        web.throttle_key(request),
        find,
        before=lambda: _guard(request, (SIGN_IN, DOMAIN_SIGN_IN)),
      )
    except LockedDown as e:
      return None, _locked_down(request, e.name, e.left)
    if wait:
      _throttled(DOMAIN_SIGN_IN)
      text = f"Too many wrong attempts. Try again in {wait} seconds."
      return None, app_web.message(request, text, 429)
    if not account:
      return None, _guess(app_web.message(request, DEAD_LINK, 400))
    return account, None

  def _set_password_page(request, account, token, error="", status=200):
    return app_web.page(
      request,
      "set_password.html",
      status,
      username=account["username"],
      domain=store.sign_in_domain,
      token=token,
      length=web.PASSWORD_LENGTH,
      error=error,
    )

  @visitor.get("/set-password")
  async def password_link_page(request: Request, token: str = ""):
    if not _is_auth_host(request):
      return Response(status_code=404)
    account, refusal = await _password_link(request, token)
    return refusal or _set_password_page(request, account, token)

  @visitor.post("/set-password")
  async def set_password_by_link(
    request: Request, token: str = Form(""), password: str = Form("")
  ):
    if refusal := _not_our_form(request):
      return refusal
    account, refusal = await _password_link(request, token)
    if refusal:
      return refusal
    if len(password) < web.PASSWORD_LENGTH:
      return _set_password_page(request, account, token, TOO_SHORT, 400)
    if not await store.set_password(account["id"], password, link=token):
      return app_web.message(request, DEAD_LINK, 400)
    log.info(
      "domain account password set through a link domain_account=%s address=%s source=%s",
      account["username"],
      web.client_address(request),
      request.headers.get(frontend.SOURCE_HEADER, "-"),
    )
    # This browser may be signed in as someone else.
    return _sign_out(_visitor_session(request), "/?saved=new-password")

  def _sign_out(session, to="/"):
    if session:
      store.end_visitor_session(session["id"])
    response = RedirectResponse(to, status_code=303)
    response.delete_cookie(app_web.visitor_cookie, path="/", secure=True)
    _home_hint(response, False)
    return response

  @visitor.post("/own/sessions/{sid}/end")
  async def end_own_session(request: Request, sid: int):
    session, refusal = _own_session(request)
    if refusal:
      return refusal
    if sid == session["id"]:
      return _sign_out(session)
    mine = store.domain_account_sessions(session["domain_account_id"])
    if any(row["id"] == sid for row in mine):
      store.end_visitor_session(sid)
    return RedirectResponse("/settings", status_code=303)

  @visitor.post("/sign-out")
  async def sign_out(request: Request):
    if refusal := _not_our_form(request):
      return refusal
    return _sign_out(_visitor_session(request))

  return visitor
