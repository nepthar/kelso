import hmac
import logging
import math
import secrets
import time
from enum import Enum, auto
from typing import NamedTuple
from urllib.parse import urlencode, urlsplit

import check
import db
import frontend
import metrics
import web
from app_sessions import Link
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from policy import (
  Authorization,
  Closed,
  Deny,
  Network,
  Pass,
  PassIfTokenValid,
  SignIn,
  Visitor,
)
from presentation import STATIC
from throttle import SIGN_IN, Kind, LockedDown

import apps

log = logging.getLogger("kelso.gw")


class Failed(Enum):
  """What can go wrong once a visitor is allowed in."""

  BAD_TOKEN = auto()
  TOO_MANY = auto()
  APP_BUSY = auto()
  APP_UNREACHABLE = auto()
  SIGN_IN_FAILED = auto()
  FOREIGN_CREDENTIALS = auto()
  CHANGED = auto()


DOMAIN_SIGN_IN = "Signing in with a domain account"
SAVED = {
  "profile": "Saved.",
  "password": "Password changed. Your other browsers were signed out.",
}


class ForwardRequest(NamedTuple):
  request: Request
  host: str
  uri: str
  network: Network
  navigating: bool
  cookie_token: str | None
  cookies: str

  @property
  def back(self):
    return apps.origin(self.host) + "/" + self.uri.lstrip("/")


class Evaluated(NamedTuple):
  app: apps.App
  route: apps.Route
  kind: apps.PathKind
  outcome: Closed | Authorization
  auth: db.AuthResult | None = None
  carried: tuple[check.Token, ...] = ()
  identity: str | None = None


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
    # Home must establish a personal identity even on a public host.
    url = f"{apps.origin(route.host)}/{'.kelso/open' if p.app_account else ''}"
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

  # Step one for this request: is the host open on the network it came from?
  def _closed(request, app_id, host) -> Closed | None:
    locked_down = bool(_lockdown_left(request, app_id))
    return policy.closed(app_id, host, _network(request), locked_down)

  # Both steps, for an ordinary page.
  def _browses(request, app_id, host, account=None) -> Pass | None:
    return policy.browses(
      app_id,
      host,
      network=_network(request),
      account=account,
      locked_down=bool(_lockdown_left(request, app_id)),
    )

  codes: dict[str, dict] = {}

  visitor = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
  visitor.mount("/static", StaticFiles(directory=STATIC), name="static")
  visitor.get("/stripes.css")(app_web.stripes_response)

  # Every request on an app's host that reaches this service: /.kelso/ and a
  # paused app's whole host.
  @visitor.middleware("http")
  async def closed_or_paused(request: Request, call_next):
    host = apps.norm_host(request.url.hostname)
    app = routes.by_host(host)
    page = request.url.path != "/stripes.css" and not request.url.path.startswith(
      "/static/"
    )
    if app and page and (why := _closed(request, app.id, host)):
      return _refuse_closed(request, app, host, why, page=True)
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

  def _return_host(app: apps.App, ret: str) -> str | None:
    # urlsplit drops some of these without a word; the browser gets ret as it is.
    if not ret.isprintable() or ret != ret.strip():
      return None
    parts = urlsplit(ret)
    host = parts.netloc.lower()
    ok = host in app.hosts and parts.scheme == "https" and parts.path.startswith("/")
    # An app's login page may follow it, and read //x as another site.
    ok = ok and not apps.unclear(parts.path)
    return host if ok and store.signs_in(host) else None

  def _to_sign_in(request: Request, app: apps.App, ret: str) -> RedirectResponse:
    state = request.cookies.get(app_web.state_cookie) or secrets.token_urlsafe(24)
    query = urlencode({"app": app.id, "return": ret, "state": db.digest(state)})
    url = f"{apps.origin(gw.auth_host)}/sign-in?{query}"
    response = RedirectResponse(url, status_code=302)
    web.set_cookie(response, app_web.state_cookie, state, web.STATE_SECONDS)
    return response

  def _send_to_app(request: Request, session, app: apps.App, ret: str, state: str):
    host = _return_host(app, ret)
    if not host:
      # The route may have changed while a password was checked.
      return app_web.message(request, "This sign-in link is not valid.", 400)
    if why := _closed(request, app.id, host):
      return _refuse_closed(request, app, host, why, page=True)
    if not _browses(request, app.id, host, session["domain_account_id"]):
      return _unauthorized(request, app, session)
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

  def _evaluate(req: ForwardRequest) -> Evaluated | Closed:
    """Always use fresh route, browser link and policy facts, including after I/O."""
    hp = policy.host(req.host, req.network)
    if hp.unavailable == Closed.UNKNOWN_HOST:
      return Closed.UNKNOWN_HOST
    app = routes.by_host(hp.target)
    if not app or app.id != hp.app:
      return Closed.MISSING_OWNER
    route = app.routes[hp.target]
    kind = route.sign_in.path_kind(req.uri)
    if why := _closed(req.request, app.id, req.host):
      return Evaluated(app, route, kind, why)
    auth = None
    if not hp.is_alias:
      auth = store.auth_lookup(
        req.cookie_token, app.id, req.host, navigating=req.navigating
      )
    spec = route.sign_in.check
    carried = check.tokens_of(spec, req.request.headers, req.uri) if spec else ()
    who = Visitor(req.network, auth.account if auth else None, bool(carried))
    outcome = policy.authorize(req.host, who, kind)
    return Evaluated(
      app, route, kind, outcome, auth, carried, hp.grant_for(who.account).app_account
    )

  @visitor.get("/forward-auth")
  async def forward_auth(request: Request):
    if apps.norm_host(request.url.hostname) != "main":
      return Response(status_code=404)
    h = request.headers
    uri = h.get("x-forwarded-uri") or "/"
    navigating = _navigating(request)
    if apps.unclear(uri):
      if not navigating:
        return Response(status_code=400)
      return app_web.message(
        request, "This address is written in a way the gateway refuses.", 400
      )
    token, cookies = web.parse_cookies(
      "; ".join(h.getlist("cookie")), app_web.host_cookie, app_web.our_cookies
    )
    req = ForwardRequest(
      request,
      apps.norm_host(h.get("x-forwarded-host", "")),
      uri,
      _network(request),
      navigating,
      token,
      cookies,
    )
    before = _evaluate(req)
    match before:
      case Closed.UNKNOWN_HOST:
        return Response(status_code=401)
      case Closed():
        return Response(status_code=403)
    response = await _enforce(req, before)
    if before.kind is apps.PathKind.LOGIN and h.get("x-forwarded-method") not in (
      "OPTIONS",
      "HEAD",
    ):
      response.headers[frontend.LOGIN_HEADER] = "1"
    return response

  async def _enforce(req, before):
    app, auth, outcome = before.app, before.auth, before.outcome
    changed = auth and auth.app_account != before.identity
    match outcome:
      case Closed():
        return _refuse_closed(req.request, app, req.host, outcome, req.navigating)
      case SignIn() | Deny():
        return _refuse_visitor(req, before)
      case Pass(app_account=str()) if (
        changed and req.navigating and before.route.sign_in.starts_app_sessions
      ):
        # Re-link first: the callback clears old credentials, avoiding a 401 loop.
        return _to_sign_in(req.request, app, req.back)

    sid = auth.session if auth and not changed else None
    if not sessions.owns_credentials(
      app.id, req.host, sid, req.request.headers, req.uri, req.cookies
    ):
      return _failed(app, Failed.FOREIGN_CREDENTIALS)
    match outcome:
      case PassIfTokenValid():
        return await _admit_token(req, before)
      case Pass():
        return await _admit_pass(req, before)

  async def _admit_token(req, before):
    failed = await _check_token(req.request, before.app, before.route, before.carried)
    if _evaluate(req) != before:
      return _failed(before.app, Failed.CHANGED)
    if failed:
      return _failed(before.app, *failed)
    checks.passed(
      req.host,
      web.client_address(req.request),
      req.request.headers.get("user-agent", ""),
    )
    return Response(status_code=200, headers={"Cookie": ""})

  async def _admit_pass(req, before):
    app, route, grant = before.app, before.route, before.outcome
    if grant.throttle_login and (wait := _count_login(req.request)):
      return _too_many(app.name, wait)
    out = {}
    if not grant.forward_cookies:
      out["Cookie"] = ""
    elif req.cookies:
      out["Cookie"] = req.cookies
    if grant.app_account and route.sign_in.sends_headers:
      started = kelsod.cached_sign_in(app.id, route.name, grant.app_account)
      if started is None:
        try:
          started = await kelsod.start_sign_in(app.id, route.name, grant.app_account)
        except RuntimeError as e:
          log.error("Could not sign a visitor in to %s: %s", app.id, e)
          return _failed(app, Failed.SIGN_IN_FAILED)
        if _evaluate(req) != before:
          return _failed(app, Failed.CHANGED)
      out.update(started["headers"])
    response = Response(status_code=200, headers=out)
    return _guess(response) if grant.throttle_login else response

  # None when the app accepts the token, else what went wrong and how long to wait.
  async def _check_token(request, app, route, carried) -> tuple[Failed, int] | None:
    asked = (route.upstream, route.host, route.sign_in.check.path, carried)
    key = checks.key(*asked)
    valid = checks.known(key)
    if valid is None:
      # Only a token the app does not accept counts: a client's own token must
      # never lock it out.
      key = web.throttle_key(request)

      def wait() -> int:
        return throttle.wait(Kind.LOGIN, key) or _lockdown_left(request, app.id)

      def fail() -> None:
        throttle.fail(Kind.LOGIN, key)

      if left := wait():
        return Failed.TOO_MANY, left
      try:
        valid = await checks.ask(*asked, wait=wait, fail=fail)
      except check.TooMany as e:
        return Failed.TOO_MANY, e.wait
      except check.Busy:
        return Failed.APP_BUSY, 1
      except RuntimeError as e:
        log.warning("Could not check a token with %s: %s", app.id, e)
        return Failed.APP_UNREACHABLE, 0
    return None if valid else (Failed.BAD_TOKEN, 0)

  # The three ways a request to an app's host is turned away, one per cause.
  # Each only picks how to say what was already decided.

  # Step one said no: the host is shut on this network.
  def _refuse_closed(request, app, host, why: Closed, page: bool) -> Response:
    match why:
      case Closed.LOCKDOWN:
        return _locked_down(request, app.name, _lockdown_left(request, app.id), page)
      case Closed.INTERNET_OFF | Closed.ROUTE_OFF:
        return _not_on_internet(request, app, page)
      case Closed.NO_GRANTS if page:
        return _no_one_signs_in(request, app)
      case Closed.PAUSED if page:
        return app_web.message(request, f"{host} is paused.", 503)
      case Closed.PAUSED:
        return Response(status_code=503)
      case _:
        return Response(status_code=403)

  # Step two said no: this visitor has too little here.
  def _refuse_visitor(req, before):
    if before.carried:
      return Response(status_code=401)
    match before.outcome:
      case SignIn() if req.navigating:
        return _to_sign_in(req.request, before.app, req.back)
      case Deny(signed_in=True):
        if not req.navigating:
          return Response(status_code=403)
        text = (
          f"Your account cannot open {req.host}. Check your access on {gw.auth_host}."
        )
        return app_web.message(req.request, text, 403)
      case Deny() if req.navigating:
        return _no_one_signs_in(req.request, before.app)
      case _:
        return Response(status_code=401)

  # Allowed in, but forwarding went wrong.
  def _failed(app, why: Failed, retry_after: int = 0) -> Response:
    match why:
      case Failed.BAD_TOKEN:
        return _guess(Response(status_code=401))
      case Failed.TOO_MANY:
        return _too_many(app.name, retry_after)
      case Failed.APP_BUSY:
        return Response(status_code=503, headers={"Retry-After": str(retry_after)})
      case Failed.APP_UNREACHABLE:
        return Response(status_code=502)
      case Failed.SIGN_IN_FAILED:
        return Response("Could not sign you in.", status_code=502)
      case Failed.FOREIGN_CREDENTIALS:
        return Response(status_code=401, headers={"Clear-Site-Data": '"storage"'})
      case Failed.CHANGED:
        return Response(status_code=403)

  def _guess(response: Response) -> Response:
    response.headers[frontend.COUNT_HEADER] = "1"
    return response

  def _count_login(request) -> int:
    return throttle.count(Kind.LOGIN, web.throttle_key(request))

  def _lockdown_left(request, key: str) -> int:
    if web.from_lan(request):
      return 0
    return lockdowns.left(key)

  def _guard(request, *locks: tuple[str, str]) -> None:
    for key, name in locks:
      if left := _lockdown_left(request, key):
        raise LockedDown(name, left)

  def _locked_down(request, name: str, left: int, navigating: bool = True):
    _throttled(name)
    headers = {"Retry-After": str(left), frontend.COUNT_HEADER: "0"}
    if not navigating:
      return Response(status_code=429, headers=headers)
    minutes = math.ceil(left / 60)
    text = (
      f"{name} is locked down: too many denied requests from the internet. "
      f"Try again in {minutes} minute{'' if minutes == 1 else 's'}."
    )
    response = app_web.message(request, text, 429)
    response.headers.update(headers)
    return response

  def _throttled(name: str) -> None:
    gw.metrics.throttle(metrics.DOMAIN_SIGN_IN if name == DOMAIN_SIGN_IN else name)

  def _too_many(name: str, wait: int) -> Response:
    _throttled(name)
    # No body: some TV apps crash on one where they expect the app's.
    return Response(status_code=429, headers={"Retry-After": str(wait)})

  def _not_on_internet(request, app, navigating):
    if not navigating:
      return Response(status_code=403)
    return app_web.message(request, f"{app.name} is not open to the internet.", 403)

  def _no_one_signs_in(request, app):
    text = (
      f"No one can sign in to {app.name} yet. Whoever runs this gateway can"
      " grant it to a user."
    )
    return app_web.message(request, text, 403)

  def _app_sign_in_page(request, app, ret, state, status=200, error=""):
    host = urlsplit(ret).netloc.lower()
    if not policy.host(host, _network(request)).sign_in_helps:
      return _no_one_signs_in(request, app)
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

  def _unauthorized(request, app, session):
    return app_web.page(
      request, "unauthorized.html", 403, app=app, username=session["username"]
    )

  @visitor.get("/sign-in")
  async def sign_in_page(
    request: Request,
    app: str = "",
    ret: str = Query("", alias="return"),
    state: str = "",
  ):
    if not _is_auth_host(request):
      return Response(status_code=404)
    found = routes.loaded().get(app)
    if not found or not (host := _return_host(found, ret)):
      return app_web.message(request, "This sign-in link is not valid.", 400)
    if why := _closed(request, found.id, host):
      return _refuse_closed(request, found, host, why, page=True)
    session = _visitor_session(request)
    if not session:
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
      back = ret if _return_host(app, ret) == host else f"{apps.origin(host)}/"
      return _to_sign_in(request, app, back)
    if _return_host(app, ret) != host:
      return app_web.message(request, "This sign-in link is not valid.", 400)

    def current():
      if routes.by_host(host) is not app:
        return None
      return _browses(request, app.id, host, session["domain_account_id"])

    p = current()
    if not p:
      return _unauthorized(request, app, session)
    outcome = await sessions.link(app, host, session, p, ret, current)
    if outcome.kind is Link.REFUSED:
      return app_web.message(
        request, f"{app.name} will not let you in: {outcome.detail}", 403
      )
    if outcome.kind is Link.ERROR:
      return app_web.message(request, f"Could not sign you in to {app.name}.", 502)
    if outcome.kind is Link.SIGN_IN_AGAIN:
      return _to_sign_in(request, app, ret)
    response = RedirectResponse(outcome.landing, status_code=302)
    cookies = outcome.cookies or {}
    for name in request.cookies:
      if name != app_web.host_cookie and name not in cookies:
        response.delete_cookie(name, path="/", secure=True)
    # Not "cookies": that clears the whole domain's, the sign-in host's included.
    response.headers["Clear-Site-Data"] = '"storage"'
    web.set_cookie(response, app_web.host_cookie, outcome.token)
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
    if not app or not store.signs_in(host):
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
    return app_web.page(
      request,
      "home.html",
      status,
      domain=store.sign_in_domain,
      welcome=store.settings["welcome"],
      error=error,
    )

  def _own_page(request, session, error="", status=200, settings=False):
    aid = session["domain_account_id"]
    return app_web.page(
      request,
      "own.html",
      status,
      settings=settings,
      domain_account=store.domain_account(aid),
      domain=store.sign_in_domain,
      cards=_app_cards(request, session),
      sessions=store.domain_account_sessions(aid),
      this_session=session["id"],
      error=error,
      saved=SAVED.get(request.query_params.get("saved", ""), ""),
    )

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
    return _own_page(request, session, settings=True)

  @visitor.post("/domain-sign-in")
  async def domain_sign_in(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    app: str = Form(""),
    ret: str = Form("", alias="return"),
    state: str = Form(""),
  ):
    if refusal := _not_our_form(request):
      return refusal
    found = routes.loaded().get(app) if app else None
    host = found and _return_host(found, ret)
    if app and not host:
      return app_web.message(request, "This sign-in link is not valid.", 400)
    if found and (why := _closed(request, found.id, host)):
      return _refuse_closed(request, found, host, why, page=True)
    locks = [(found.id, found.name)] if found else []
    locks.append((SIGN_IN, DOMAIN_SIGN_IN))

    def again(error, status):
      if found:
        return _app_sign_in_page(request, found, ret, state, status, error)
      return _home(request, error, status)

    address = web.client_address(request)
    name = username.strip().lower().removesuffix("@" + store.sign_in_domain)
    attempt = "domain sign-in %s address=%s domain_account=%s"
    started = time.monotonic()
    try:
      wait, domain_account = await throttle.check(
        Kind.PASSWORD,
        web.throttle_key(request),
        lambda: store.check_domain_account(name, password),
        before=lambda: _guard(request, *locks),
      )
    except LockedDown as e:
      return _locked_down(request, e.name, e.left)
    if wait:
      log.info(attempt, "refused", address, "-")
      gw.metrics.attempt("domain_account", "refused", address, app or None)
      _throttled(DOMAIN_SIGN_IN)
      return again(f"Too many wrong attempts. Try again in {wait} seconds.", 429)
    await web.steady(started)
    if not domain_account:
      log.info(attempt, "wrong", address, "-")
      gw.metrics.attempt("domain_account", "wrong", address, app or None)
      return _guess(again("Wrong username or password.", 401))
    log.info(attempt, "ok", address, name)
    gw.metrics.attempt("domain_account", "ok", address, app or None, name)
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
    return response

  def _own_settings(request, session, error, status):
    return _own_page(request, session, error, status, settings=True)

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

  @visitor.post("/own/password")
  async def set_password(
    request: Request, current: str = Form(""), password: str = Form("")
  ):
    session, refusal = _own_session(request)
    if refusal:
      return refusal
    address, name = web.client_address(request), session["username"]
    try:
      wait, right = await throttle.check(
        Kind.PASSWORD,
        web.throttle_key(request),
        lambda: store.check_domain_account(name, current),
        before=lambda: _guard(request, (SIGN_IN, DOMAIN_SIGN_IN)),
      )
    except LockedDown as e:
      return _locked_down(request, e.name, e.left)
    if wait:
      _throttled(DOMAIN_SIGN_IN)
      error = f"Too many wrong attempts. Try again in {wait} seconds."
      return _own_settings(request, session, error, 429)
    if not right:
      return _guess(_own_settings(request, session, "Wrong current password.", 401))
    if len(password) < web.PASSWORD_LENGTH:
      error = f"A password needs at least {web.PASSWORD_LENGTH} characters."
      return _own_settings(request, session, error, 400)
    aid = session["domain_account_id"]
    if not await store.set_password(aid, password, keep=session):
      return _sign_out(None)
    log.info(
      "domain account password changed domain_account=%s address=%s", name, address
    )
    return RedirectResponse("/settings?saved=password", status_code=303)

  def _sign_out(session):
    if session:
      store.end_visitor_session(session["id"])
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(app_web.visitor_cookie, path="/", secure=True)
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
