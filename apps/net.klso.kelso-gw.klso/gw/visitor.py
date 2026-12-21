import hmac
import logging
import math
import secrets
import time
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
from policy import Action, Block, Token
from presentation import STATIC
from throttle import SIGN_IN, Kind, LockedDown

import apps

log = logging.getLogger("kelso.gw")
DOMAIN_SIGN_IN = "Signing in with a domain account"
SAVED = {
  "profile": "Saved.",
  "password": "Password changed. Your other browsers were signed out.",
}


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


def app_card(app: apps.App, permissions) -> AppCard | None:
  links = []
  for route in app.routes.values():
    p = permissions(app.id, route.host)
    if not p.browser:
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

  def permissions(request, app, host, account=None):
    return policy.permissions(
      app,
      host,
      lan=web.from_lan(request),
      account=account,
      locked_down=bool(_lockdown_left(request, app)),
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
    if app and page and _closed(request, app, host):
      return _not_on_internet(request, app, True)
    if app and page and (left := _lockdown_left(request, app.id)):
      return _locked_down(request, app.name, left)
    if app and page and store.access(app.id, host).paused:
      return app_web.message(request, f"{host} is paused.", 503)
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
    if not host or _closed(request, app, host) or store.access(app.id, host).paused:
      # The route may have changed while a password was checked.
      return app_web.message(request, "This sign-in link is not valid.", 400)
    if not permissions(request, app.id, host, session["domain_account_id"]).browser:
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

  # Hot path: runs on every request to every gated app.
  @visitor.get("/forward-auth")
  async def forward_auth(request: Request):
    if apps.norm_host(request.url.hostname) != "main":
      return Response(status_code=404)
    h = request.headers
    host = apps.norm_host(h.get("x-forwarded-host", ""))
    alias = policy.alias_target(host)
    target = alias[1] if alias else host
    app = routes.by_host(target)
    if not app or (alias and app.id != alias[0]):
      return Response(status_code=403 if alias else 401)
    navigating = _navigating(request)
    uri = h.get("x-forwarded-uri") or "/"
    if apps.unclear(uri):
      if not navigating:
        return Response(status_code=400)
      return app_web.message(
        request, "This address is written in a way the gateway refuses.", 400
      )
    route = app.routes[target]
    kind = route.sign_in.path_kind(uri)
    response = await _authorize(request, app, route, host, kind, uri, navigating)
    # Only the proxy knows the final status. Mark the original path even if
    # the internet switch below requires a gateway session.
    if kind is apps.PathKind.LOGIN and h.get("x-forwarded-method") not in (
      "OPTIONS",
      "HEAD",
    ):
      response.headers[frontend.LOGIN_HEADER] = "1"
    return response

  async def _authorize(request, app, route, host, kind, uri, navigating):
    h = request.headers
    sign_in = route.sign_in
    token, stripped = web.parse_cookies(
      "; ".join(h.getlist("cookie")), app_web.host_cookie, app_web.our_cookies
    )
    auth = (
      store.auth_lookup(token, app.id, host, navigating=navigating)
      if host == route.host
      else None
    )
    p = permissions(request, app.id, host, auth.account if auth else None)
    if p.blocked == Block.LOCKDOWN:
      return _locked_down(
        request, app.name, _lockdown_left(request, app.id), navigating
      )
    if p.blocked in (Block.INTERNET_OFF, Block.ROUTE_OFF):
      return _not_on_internet(request, app, navigating)
    carried = check.tokens_of(sign_in.check, h, uri) if sign_in.check else ()
    action = p.request(
      kind, navigating=navigating, token=Token.UNCHECKED if carried else Token.ABSENT
    )
    if action == Action.PAUSED:
      return (
        app_web.message(request, f"{host} is paused.", 503)
        if navigating
        else Response(status_code=503)
      )
    if action == Action.FORBIDDEN:
      if navigating and auth and not p.blocked:
        return app_web.message(
          request,
          f"Your account cannot open {host}. Check your access on {gw.auth_host}.",
          403,
        )
      return Response(status_code=403)
    if action == Action.SIGN_IN:
      return _to_sign_in(
        request, app, apps.origin(host) + (uri if uri.startswith("/") else "/" + uri)
      )
    if action == Action.UNAUTHORIZED:
      return Response(status_code=401)
    if not sessions.owns_credentials(
      app.id, host, auth.session if auth else None, h, uri, stripped
    ):
      return Response(status_code=401, headers={"Clear-Site-Data": '"storage"'})

    def unchanged():
      if routes.by_host(route.host) is not app:
        return False
      current = store.auth_lookup(token, app.id, host, navigating=navigating)
      return (
        current == auth
        and permissions(request, app.id, host, auth.account if auth else None) == p
      )

    if action == Action.CHECK_TOKEN:
      result = await _checked(request, app, route, carried)
      if isinstance(result, Response):
        return result
      if not unchanged() or p.request(kind, token=result) != Action.PASS:
        return _guess(Response(status_code=401))
      checks.passed(host, web.client_address(request), h.get("user-agent", ""))
      return Response(status_code=200, headers={"Cookie": ""})

    if not auth and kind == apps.PathKind.LOGIN and (wait := _count_login(request)):
      return _too_many(app.name, wait)
    out = {}
    if not p.browser:
      out["Cookie"] = ""
    elif stripped:
      out["Cookie"] = stripped
    if action == Action.APP_ACCOUNT and sign_in.sends_headers:
      started = kelsod.cached_sign_in(app.id, route.name, p.app_account)
      if started is None:
        try:
          started = await kelsod.start_sign_in(app.id, route.name, p.app_account)
        except RuntimeError as e:
          log.error("Could not sign a visitor in to %s: %s", app.id, e)
          return Response("Could not sign you in.", status_code=502)
        if not unchanged():
          return Response(status_code=403)
      out |= started["headers"]
    response = Response(status_code=200, headers=out)
    return _guess(response) if not auth and kind == apps.PathKind.LOGIN else response

  async def _checked(request, app, route, carried) -> Response | Token:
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
        return _too_many(app.name, left)
      try:
        valid = await checks.ask(*asked, wait=wait, fail=fail)
      except check.TooMany as e:
        return _too_many(app.name, e.wait)
      except check.Busy:
        return Response(status_code=503, headers={"Retry-After": "1"})
      except RuntimeError as e:
        log.warning("Could not check a token with %s: %s", app.id, e)
        return Response(status_code=502)
    return Token.VALID if valid else Token.INVALID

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

  def _closed(request, app, host) -> bool:
    return permissions(request, app.id, host).blocked in (
      Block.ROUTE_OFF,
      Block.INTERNET_OFF,
    )

  def _not_on_internet(request, app, navigating):
    if not navigating:
      return Response(status_code=403)
    return app_web.message(request, f"{app.name} is not open to the internet.", 403)

  def _app_sign_in_page(request, app, ret, state, status=200, error=""):
    grants = policy.grants(app.id, urlsplit(ret).hostname)
    if not grants.accounts and not grants.groups:
      text = (
        f"No one can sign in to {app.name} yet. Whoever runs this gateway can"
        " grant it to a user."
      )
      return app_web.message(request, text, 403)
    return app_web.page(
      request,
      "sign_in.html",
      status,
      app=app,
      host=urlsplit(ret).netloc.lower(),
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
    if _closed(request, found, host):
      return _not_on_internet(request, found, True)
    if left := _lockdown_left(request, found.id):
      return _locked_down(request, found.name, left)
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
      return permissions(request, app.id, host, session["domain_account_id"])

    p = current()
    if not p or not p.browser:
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
      p = permissions(request, app.id, link["host"], session["domain_account_id"])
      if p.browser and p.app_account:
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
      lambda aid, host: permissions(request, aid, host, session["domain_account_id"]),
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
    if found and _closed(request, found, host):
      return _not_on_internet(request, found, True)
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
