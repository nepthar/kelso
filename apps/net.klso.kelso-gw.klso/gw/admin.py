import asyncio
import collections
import hmac
import ipaddress
import logging
import math
import re
import secrets
import time
from datetime import datetime
from functools import wraps
from typing import Literal, NamedTuple
from urllib.parse import urlencode

import api
import caa_setup
import db
import frontend
import lookups
import metrics
import reach
import rules
import themes
import throttle
import web
from cloudflare import Failed, Zone
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from grant_view import Op
from lookups import Unread, Wrong
from paths import local_path
from policy import Grant, Level, Network
from presentation import STATIC
from reach import Preview

import apps

log = logging.getLogger("kelso.gw")
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
TOKEN_NAME = re.compile(r"[A-Za-z0-9._-]{1,40}")
BOUNCER = "apps/net.klso.kelso-gw.klso/fe/bouncer"
# These go into shell commands an operator pastes on another machine.
KELSO_SOURCE = re.compile(r"https://[A-Za-z0-9._:/~-]+")
KELSO_COMMIT = re.compile(r"[0-9a-f]{40}")
ACCOUNTS = "/admin/domain-accounts"
# How long a token entered in Add domain is held for the steps after it.
OFFER_SECONDS = 600
LISTS = ("addresses", "hosts", "methods")
# See visitorHeader in fe/control.go.
REQUEST_HEADERS = {
  "accept",
  "accept-encoding",
  "accept-language",
  "authorization",
  "cache-control",
  "content-length",
  "content-type",
  "expect",
  "origin",
  "pragma",
  "range",
  "referer",
  "user-agent",
  "x-forwarded-method",
  "x-forwarded-uri",
}
SCOPES = {
  "routes": "add and remove routes",
  "look": "see live requests and rules",
  "rules": "see live requests, and add and end rules",
}


def _done(to: str) -> RedirectResponse:
  return RedirectResponse(to, status_code=303)


# One answer for a domain's certificates, its wildcard and any for names further
# under it: ready only when all are, with every failure named.
def _certificate_summary(certificates: dict[str, dict]) -> dict:
  waiting, problems, until = [], [], []
  failed = False
  for name, c in sorted(certificates.items()):
    error = c.get("error", "")
    if c.get("ready"):
      until.append(c.get("not_after", ""))
      if error:
        problems.append((name, f"renewal failed: {error}"))
    elif error:
      failed = True
      problems.append((name, error))
    else:
      waiting.append(name)
  return {
    "state": "failed" if failed else "waiting" if waiting else "ready",
    "waiting": waiting,
    "problems": problems,
    "until": min(until, default=""),
  }


def _relay_address(address: str, ipv6: str) -> tuple[str, str]:
  host, sep, port = address.strip().partition(":")
  if not sep:
    port = "43010"
  try:
    ip = ipaddress.IPv4Address(host)
    if not re.fullmatch("[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
      raise ValueError
  except ValueError:
    raise ValueError(
      "A relay address needs an IPv4 address and optional UDP port, such as 203.0.113.7:43010."
    ) from None
  ipv6 = ipv6.strip()
  if ipv6:
    try:
      fallback = ipaddress.IPv6Address(ipv6)
      if fallback.scope_id or fallback.ipv4_mapped:
        raise ValueError
    except ValueError:
      raise ValueError(
        "Enter an IPv6 address without a port, or leave it empty."
      ) from None
    ipv6 = str(fallback)
  return f"{ip}:{int(port)}", ipv6


class RelayBuild(NamedTuple):
  url: str
  commit: str
  folder: str = BOUNCER


# None when the relay machine could not fetch the kelso this gateway runs from.
def _relay_build(source: str, commit: str) -> RelayBuild | None:
  if not KELSO_SOURCE.fullmatch(source) or not KELSO_COMMIT.fullmatch(commit):
    return None
  # docker build takes an https URL for a git repository only if it ends in .git.
  return RelayBuild(source.rstrip("/").removesuffix(".git") + ".git", commit)


# Host networking, so the relay sees each visitor's own address.
# Binding ports under 1024 needs NET_BIND_SERVICE.
def _relay_command(build: RelayBuild, key: str) -> str:
  return (
    f'docker build -t bouncer "{build.url}#{build.commit}:{build.folder}" &&\n'
    "{ docker rm -f bouncer-relay 2>/dev/null || true; } &&\n"
    "docker run -d --name bouncer-relay --restart unless-stopped --network host \\\n"
    "  --user 0:0 --cap-drop ALL --cap-add NET_BIND_SERVICE --read-only \\\n"
    f"  -e BOUNCER_KEY={key} \\\n  bouncer"
  )


def _timestamp(rfc3339: str | None) -> float | None:
  return datetime.fromisoformat(rfc3339).timestamp() if rfc3339 else None


def _url_host(hostname: str) -> str:
  return f"[{hostname}]" if ":" in hostname else hostname


# The first of a relayed name's facts that keeps it from visitors, in words.
def _relay_problem(name: dict) -> str:
  if name["caa"] == "not checked yet":
    return "its CAA record is not checked yet"
  if name["caa"] != "ok":
    return name["caa"]
  if name["certificate"] == "waiting":
    return "waiting for its certificate"
  if name["certificate"] != "ready":
    return f"no certificate: {name['certificate']}"
  return "" if name["relay"] == "accepted" else name["relay"]


REFUSAL_STATUS = {
  "blocked": "Blocked",
  "full": "At capacity",
  "address-limit": "Address limit",
  "busy": "Relay busy",
  "closed": "Relay closed",
  "unknown-name": "Unknown host",
  "no-hostname": "No valid hostname",
  "untrusted-proxy": "Untrusted proxy",
  "wrong-peer": "Unexpected peer IP",
  "wrong-server-name": "Unknown Origin Server Name",
  "missing-visitor": "Missing visitor IP",
  "invalid-visitor": "Invalid visitor IP",
}


def _way_in(r):
  if r["origin"] == "lan":
    return "LAN"
  if source := r.get("source"):
    return f"internet, source {source}" if r["client"] else f"peer for {source}"
  if not r["client"]:
    return "proxy peer"
  if r["via"] == "direct" and not r["blockable"]:
    return "LAN or internet, direct"
  return f"internet, {r['via']}"


def _requests(found: list[dict]) -> list[dict]:
  return [
    {
      "time": r["time"],
      "address": r["client"] or r["peer"],
      # What a rule on this visitor should name.
      "block": throttle.address_key(r["client"]),
      "blockable": r["blockable"],
      "from": _way_in(r),
      "host": r["host"],
      "method": r["method"],
      "path": r["path"],
      "status": REFUSAL_STATUS.get(r["refusal"], "Refused")
      if r.get("refusal")
      else r["status"],
      "ms": None if r.get("refusal") else round(r["ms"]),
      "user_agent": r["user_agent"],
      "rule": r["rule"],
    }
    for r in found
  ]


# An empty field of the rule form is no condition.
def _when_from_form(form) -> dict:
  when = {
    key: re.split(r"[\s,]+", str(form[key]).strip())
    for key in LISTS
    if str(form.get(key) or "").strip()
  }
  when |= {
    key: str(form[key])
    for key in ("path", "user_agent")
    if str(form.get(key) or "").strip()
  }
  if when.get("path"):
    when["path_is"] = str(form.get("path_is") or "")
  return when


# A rule as the Rules page shows it: its times as Unix seconds.
def _rule_row(rule: dict) -> dict:
  times = ("created", "expires_at", "ended_at", "last")
  short = rule["summary"].removesuffix(", for visitors from the internet")
  return rule | {"short": short} | {f"t_{key}": _timestamp(rule[key]) for key in times}


def _internet(known: dict, settings: dict) -> dict | None:
  if not settings.get("relay_address"):
    return None
  relay = known.get("relay") or {}
  slots = relay.get("slots") or 0
  ceiling = int(settings.get("relay_limit") or 0) or slots
  # A relay with fewer slots than the saved limit applies its own.
  if slots:
    ceiling = min(ceiling, slots)
  off = bool(settings.get("internet_off"))
  return {
    "connected": bool(relay.get("connected")) and not off,
    "error": relay.get("error"),
    "address": relay.get("address") or settings["relay_address"],
    # Where the relay sees this gateway connect from.
    "seen_from": relay.get("seen_from") or "",
    "active": relay.get("active", 0),
    "ceiling": ceiling,
  }


def build_admin(gw) -> FastAPI:
  app_web = gw.admin_web
  app_web.templates.env.globals |= {
    "duration_labels": rules.DURATION_LABELS,
    "over": reach.OVER,
    "client_paths": reach.client_paths,
  }
  store = gw.store
  routes = gw.routes
  kelsod = gw.kelsod
  cfg = gw.config
  shown_once: dict[tuple[str, str], str] = {}

  admin = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
  admin.mount("/static", StaticFiles(directory=STATIC), name="static")
  admin.get("/stripes.css")(app_web.stripes_response)
  admin.include_router(api.build_api_router(gw))

  @admin.middleware("http")
  async def admin_guard(request: Request, call_next):
    key = request.headers.get(frontend.ADMIN_HEADER, "")
    # An empty link key must never match.
    by_admin_port = bool(cfg.link_key) and hmac.compare_digest(
      key.encode(), cfg.link_key.encode()
    )
    if not by_admin_port or frontend.PUBLIC_HEADER in request.headers:
      return Response(status_code=404)
    path = request.url.path
    by_token = path.startswith("/api/") and (
      api.needs(request.method, path) != api.ADMIN
    )
    if by_token:
      auth = request.headers.get("authorization", "")
      token = store.token(auth[7:]) if auth.startswith("Bearer ") else None
      if not token:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
      need = api.needs(request.method, path)
      if need not in api.SCOPES.get(token["scope"], ()):
        return JSONResponse(
          {
            "error": f"The token {token['name']} may not do this: it needs the "
            f"{need} scope and has {token['scope']}. Make one that may on the "
            "gateway's Settings page."
          },
          status_code=403,
        )
      request.state.made_by = token["name"]
      return await call_next(request)
    if path.startswith("/static/") or path == "/stripes.css":
      return await call_next(request)
    if request.method not in ("GET", "HEAD"):
      # Always https: the frontend ends TLS in front of this listener.
      if not app_web.same_origin(request, f"https://{request.headers.get('host')}"):
        return app_web.message(request, "This form was sent from another site.", 403)
    # Background refreshes must not keep the admin signed in.
    polling = path in ("/admin/live/requests", "/admin/status/now", "/admin/rules/test")
    cookie = request.cookies.get(app_web.admin_cookie)
    if path == "/admin/sign-in" or store.admin_session(cookie, slide=not polling):
      request.state.made_by = "admin"
      return await call_next(request)
    if polling or path.startswith("/api/"):
      return JSONResponse({"error": "Signed out"}, status_code=401)
    return RedirectResponse("/admin/sign-in", status_code=303)

  def _admin_page(request, name, status=200, **context):
    return app_web.page(
      request,
      name,
      status,
      domain=", ".join(sorted(store.domains)) or "No domain yet",
      sign_in_domain=store.sign_in_domain,
      here=context.pop("here", request.url.path),
      **context,
    )

  # The change is kept either way; a page that could not hand it on says so.
  async def _pushed(request, where: str, page=None):
    if not (problem := await gw.push()):
      return _done(where)
    return (page or _apps_page)(request, problem, 502)

  def _show_once(request, where: str, secret: str) -> RedirectResponse:
    shown_once[(request.cookies.get(app_web.admin_cookie, ""), where)] = secret
    return _done(where)

  def _shown_once(request) -> str:
    key = (request.cookies.get(app_web.admin_cookie, ""), request.url.path)
    return shown_once.pop(key, "")

  def _sign_in_page(request, error="", status=200):
    return app_web.page(request, "admin_sign_in.html", status, error=error)

  @admin.get("/admin/sign-in")
  async def admin_sign_in_page(request: Request):
    return _sign_in_page(request)

  @admin.post("/admin/sign-in")
  async def admin_sign_in(request: Request, password: str = Form("")):
    return await web.steadily(_check_admin_password(request, password))

  async def _check_admin_password(request, password):
    address = web.client_address(request)

    async def matches():
      # An empty admin_password must never match.
      return bool(cfg.admin_password) and hmac.compare_digest(
        password.encode(), cfg.admin_password.encode()
      )

    wait, right = await gw.throttle.check(
      throttle.Kind.ADMIN, web.throttle_key(request), matches
    )
    if wait:
      log.info("admin sign-in refused address=%s", address)
      gw.metrics.attempt("admin", "refused", address)
      gw.metrics.throttle(metrics.ADMIN)
      error = f"Too many wrong attempts. Try again in {wait} seconds."
      return _sign_in_page(request, error, 429)
    if not right:
      log.info("admin sign-in wrong address=%s", address)
      gw.metrics.attempt("admin", "wrong", address)
      return _sign_in_page(request, "Wrong password.", 401)
    log.info("admin sign-in ok address=%s", address)
    gw.metrics.attempt("admin", "ok", address)
    response = RedirectResponse("/admin", status_code=303)
    response.set_cookie(
      app_web.admin_cookie,
      store.new_admin_session(),
      secure=True,
      httponly=True,
      samesite="lax",
    )
    return response

  @admin.post("/admin/sign-out")
  async def admin_sign_out(request: Request):
    store.end_admin_session(request.cookies.get(app_web.admin_cookie))
    # Each holds a DNS token for an Add domain nobody is here to finish.
    offers.clear()
    response = RedirectResponse("/admin/sign-in", status_code=303)
    response.delete_cookie(app_web.admin_cookie, path="/", secure=True)
    return response

  @admin.get("/")
  @admin.get("/admin")
  async def admin_root():
    return RedirectResponse("/admin/apps", status_code=303)

  @admin.get("/admin/status")
  @admin.get("/admin/status/now")
  async def admin_status(request: Request):
    return _status_page(request)

  def _status_page(request, error="", status=200):
    partial = request.url.path.endswith("/now")
    now = time.time()
    loaded_apps = routes.loaded()
    return _admin_page(
      request,
      "status_now.html" if partial else "status.html",
      status,
      title="Status",
      here="/admin/status",
      error=error,
      no_domain=not store.domains,
      local_off=bool(store.settings.get("local_off")),
      local_active=sum(h.open_on(Network.LAN) for h in gw.policy.hosts.values()),
      internet_offered=any(h.offered for h in gw.policy.hosts.values()),
      internet_active=sum(
        h.open_on(Network.INTERNET) for h in gw.policy.hosts.values()
      ),
      frontend=gw.frontend,
      internet=_internet(gw.known(), store.settings),
      extra_lan_subnets=cfg.extra_lan_subnets,
      internet_off=bool(store.settings.get("internet_off")),
      lockdowns={
        key: (_lockdown_name(key, loaded_apps), math.ceil(left / 60))
        for key, left in gw.lockdowns.locked().items()
      },
      sessions=store.visitor_sessions(),
      checked=[
        (c, app) for c in gw.checks.clients() if (app := routes.by_host(c.host))
      ],
      minute=gw.metrics.minute(now),
      auth_log=list(gw.metrics.auth_log()),
      sign_in_problem=gw.sign_in_problem,
      broken=gw.grant_view.broken(),
      # An app that is stopped has no routes either: only a person's grant says
      # someone expects to get in.
      orphaned=[
        o
        for o in gw.grant_view.orphans()
        if any(g.account is not None for _, g in o.grants)
      ],
    )

  @admin.get("/admin/live")
  async def admin_live(
    request: Request,
    show: rules.Show = "all",
    span: Literal["day", "week", "month"] = "day",
  ):
    _, hours, lasted = metrics.SPANS[span]

    def tab(key):
      query = ({"span": key} if key != "day" else {}) | (
        {"show": show} if show != "all" else {}
      )
      return "/admin/live" + ("?" + urlencode(query) if query else "")

    return _admin_page(
      request,
      "live.html",
      title="Live",
      show=show,
      hosts=sorted(
        ({gw.auth_host} if gw.auth_host else set())
        | {h for a in routes.loaded().values() for h in a.routes}
      ),
      top_addresses=store.top_addresses(int(time.time() - 86400) // 3600 * 3600),
      history=await asyncio.to_thread(gw.metrics.history, hours),
      spans=[(key, label, tab(key)) for key, (label, _, _) in metrics.SPANS.items()],
      span=span,
      lasted=lasted,
      relay_set=bool(store.settings.get("relay_address")),
    )

  @admin.get("/admin/live/requests")
  async def admin_requests(
    show: rules.Show = "all",
    only: str = Query("", alias="host"),
    origin: Literal["", "lan", "internet"] = Query("", alias="from"),
  ):
    try:
      found = await asyncio.to_thread(
        gw.frontend.recent, show, None if only or origin else 100
      )
    except RuntimeError as e:
      return JSONResponse({"error": str(e)}, status_code=502)
    sent = found["sent"]
    hosts = []
    if gw.auth_host:
      hosts.append(
        {
          "host": gw.auth_host,
          "app": "Sign-in host",
          "bytes": sent.get(gw.auth_host),
          "destination": "This gateway",
        }
      )
    for app in routes.loaded().values():
      for host, route in app.routes.items():
        if host == gw.auth_host:
          continue
        hosts.append(
          {
            "host": host,
            "app": app.name,
            "bytes": sent.get(host),
            "destination": route.upstream,
            "maker": "you" if route.made_by == "admin" else route.made_by,
            "state": gw.grant_view.live_state(host, bool(gw.lockdowns.left(app.id))),
          }
        )
    return {
      "rows": _requests(
        [
          r
          for r in found["requests"]
          if only in ("", r["host"]) and origin in ("", r["origin"])
        ][-100:]
      ),
      "instance": found["instance"],
      "routes": hosts,
      "elapsed_ms": found["elapsed_ms"],
    }

  def _rules_page(request, error="", status=200, block=None):
    shown = [_rule_row(r) for r in rules.listed(gw)]
    return _admin_page(
      request,
      "rules.html",
      status,
      title="Rules",
      here="/admin/rules",
      error=error or gw.frontend.error,
      active=[r for r in shown if r["state"] == "active"],
      ended=[r for r in shown if r["state"] != "active"][:50],
      started=_timestamp((gw.frontend.status or {}).get("started_at")),
      block=block,
    )

  @admin.get("/admin/rules")
  async def admin_rules(request: Request):
    return _rules_page(request)

  @admin.post("/admin/rules/test")
  async def admin_test_rule(request: Request):
    when = _when_from_form(await request.form())
    error = ""
    try:
      found = await rules.preview(gw, when, rows=100)
    except ValueError as e:
      # Half typed: the list stays live, with nothing marked.
      error = str(e)
      try:
        found = await rules.preview(gw, {}, rows=100)
      except (ValueError, RuntimeError) as e:
        return api.refusal(e)
    except RuntimeError as e:
      return api.refusal(e)
    rows = found.get("rows") or []
    return {
      "error": error,
      "ready": bool(when) and not error,
      **{
        k: found[k]
        for k in ("summary", "hint", "examined", "matched", "answered", "addresses")
      },
      "rows": [
        shown | {"met": r["met"], "match": r["match"]}
        for shown, r in zip(_requests(rows), rows, strict=True)
      ],
    }

  @admin.post("/admin/rules")
  @admin.post("/admin/rules/{rid}/edit")
  async def admin_save_rule(request: Request, rid: str = ""):
    form = await request.form()
    try:
      _, problem = await rules.add(
        gw,
        _when_from_form(form),
        str(form.get("note") or ""),
        str(form.get("lasts") or ("keep" if rid else "1h")),
        "admin",
        edit_id=rid,
      )
    except (LookupError, rules.Conflict) as e:
      return _rules_page(request, str(e), 404 if isinstance(e, LookupError) else 409)
    except (ValueError, RuntimeError) as e:
      block = {key: str(value) for key, value in form.items()}
      block["edit_id"] = rid
      status = 400 if isinstance(e, ValueError) else 502
      return _rules_page(request, str(e), status, block)
    return _done("/admin/rules") if not problem else _rules_page(request, problem, 502)

  @admin.post("/admin/rules/{rid}/reapply")
  async def admin_reapply_rule(request: Request, rid: str):
    try:
      _, problem = await rules.reapply(gw, rid, "admin")
    except (LookupError, rules.Conflict) as e:
      return _rules_page(request, str(e), 404 if isinstance(e, LookupError) else 409)
    except (ValueError, RuntimeError) as e:
      return _rules_page(request, str(e), 400 if isinstance(e, ValueError) else 502)
    return _done("/admin/rules") if not problem else _rules_page(request, problem, 502)

  @admin.post("/admin/rules/{rid}/end")
  async def admin_end_rule(request: Request, rid: str):
    try:
      _, problem = await rules.end(gw, rid, "admin")
    except (LookupError, rules.Conflict) as e:
      return _rules_page(request, str(e), 404 if isinstance(e, LookupError) else 409)
    return _done("/admin/rules") if not problem else _rules_page(request, problem, 502)

  @admin.post("/admin/sessions/{sid}/end")
  async def end_session(sid: int):
    store.end_visitor_session(sid)
    return _done("/admin/status")

  def _ways_in(host) -> tuple[list[str], list[str]]:
    """How the internet reaches this hostname, and what keeps a relay out."""
    if store.settings.get("internet_off") or not gw.policy.host(host).offered:
      return [], []
    relay = gw.known().get("relay") or {}
    relay_err = "" if relay.get("connected") else (relay.get("error") or "")
    offered = {}
    for n in relay.get("names") or []:
      problem = _relay_problem(n)
      if problem == "pending" and relay_err:
        problem = f"not connected: {relay_err}"
      offered[n["name"]] = problem
    gateways = [f"source {c['name']}" for c in store.sources()]
    reached = ["direct connections"]
    problems = []
    if store.settings.get("relay_address") and store.relays(host):
      for name in [host, gw.auth_host]:
        if problem := offered.get(name, "not offered yet"):
          problems.append(f"the relay, for {name}: {problem}")
      if not problems:
        reached.append("the relay")
    return reached + gateways, problems

  def _kelso_makers(tokens):
    return {"kelso"} | {t["name"] for t in tokens if t["address"]}

  def _matrix(loaded_apps):
    lockdowns = {
      key: (_lockdown_name(key, loaded_apps), math.ceil(left / 60))
      for key, left in gw.lockdowns.locked().items()
    }
    return gw.grant_view.access_matrix(loaded_apps, lockdowns, throttle.SIGN_IN)

  def _apps_page(request, error="", status=200):
    return _admin_page(
      request,
      "apps.html",
      status,
      title="Apps",
      here="/admin/apps",
      error=error or gw.frontend.error,
      matrix=_matrix(routes.loaded()),
      orphans=gw.grant_view.orphans(),
      signs_in=store.signs_in,
      local_off=bool(store.settings.get("local_off")),
      internet_off=bool(store.settings.get("internet_off")),
    )

  @admin.get("/admin/apps")
  async def admin_apps(request: Request):
    return _apps_page(request)

  @admin.get("/admin/apps/{host}")
  async def admin_app(request: Request, host: str):
    app = routes.by_host(host)
    if not app or host not in app.routes:
      return _apps_page(request, "That hostname is no longer registered.", 404)
    route = app.routes[host]
    row = next(r for r in _matrix({app.id: app}) if r["route"].host == host)
    tokens = store.tokens()
    token = next((t for t in tokens if t["name"] == route.made_by), None)
    grants = gw.grant_view.host_rows(app.id, host)
    reached, warnings = _ways_in(host)
    return _admin_page(
      request,
      "app.html",
      title=app.name.capitalize(),
      back="/admin/apps",
      error=gw.frontend.error,
      app=app,
      route=route,
      token=token,
      removable=route.made_by not in _kelso_makers(tokens),
      paused=row["paused"],
      cells=row["cells"],
      reached=reached,
      warnings=warnings,
      local_off=bool(store.settings.get("local_off")),
      internet_off=bool(store.settings.get("internet_off")),
      targets=[(app, route)] if store.signs_in(host) else [],
      people=store.domain_accounts(),
      grants=[r for r in grants if isinstance(r.grant.account, int)],
      members=[r for r in grants if r.grant.account == "all"],
      anyone=[r for r in grants if r.grant.account is None],
    )

  def _targets(loaded):
    """The routes a grant can be for."""
    return sorted(
      (
        (a, r)
        for a in loaded.values()
        for r in a.routes.values()
        if store.signs_in(r.host)
      ),
      key=lambda pair: pair[1].host,
    )

  def _lockdown_name(key, loaded_apps) -> str:
    if key == throttle.SIGN_IN:
      return "Domain account sign-in"
    found = loaded_apps.get(key)
    return found.name if found else key

  @admin.post("/admin/lockdowns/lift")
  async def lift_lockdown(request: Request, key: str = Form()):
    gw.lockdowns.lift(key)
    if key != throttle.SIGN_IN:
      return await _pushed(request, "/admin/status", _status_page)
    return _done("/admin/status")

  # Each change below is also answered at <its path>/preview: what it would do,
  # from the same form, without saving it.
  def _previewing(request) -> bool:
    return request.url.path.endswith("/preview")

  def _preview(*previews: Preview, error="", nothing=""):
    if error:
      return JSONResponse({"error": error}, status_code=400)
    return {"previews": gw.grant_view.as_json(*previews), "nothing": nothing}

  @admin.get("/admin/grants")
  async def admin_grants(request: Request):
    return _admin_page(
      request,
      "all_grants.html",
      title="All Grants",
      grants=gw.grant_view.all_rows(),
      targets=_targets(routes.loaded()),
      people=store.domain_accounts(),
      error=gw.frontend.error,
    )

  @admin.get("/admin/grants/accounts")
  async def admin_grant_accounts(app: str = "", host: str = ""):
    found = routes.loaded().get(app)
    route = found.routes.get(apps.norm_host(host)) if found else None
    if route is None or not route.sign_in.signs_in_as_account:
      return JSONResponse({"error": "No matching route."}, status_code=404)
    if not route.sign_in.lists_accounts:
      return {"accounts": []}
    try:
      return {"accounts": await kelsod.app_accounts(app, route.name)}
    except (apps.Refused, RuntimeError):
      return {"accounts": [], "note": "Account list currently not available"}

  @admin.get("/admin/grants/test")
  async def test_grant(
    op: Op,
    id: int | None = None,
    app: str = "",
    host: str = "",
    account: int | Literal["all"] | None = None,
    scope: db.Scope = db.Scope.ANY,
    level: Level = Level.PASS,
    app_account: str = "",
  ):
    """What creating, updating or deleting a grant through /api/grants would do.
    `update` and `delete` take the grant's id, the others the grant as it would
    be."""
    try:
      if op != "create" and id is None:
        raise ValueError("Name the grant to change by its id.")
      new = Grant(app, host, account, scope, level, app_account.strip() or None)
      return _preview(*gw.grant_view.test(op, id, new))
    except (LookupError, ValueError) as e:
      return api.refusal(e)

  @admin.post("/admin/status/network")
  @admin.post("/admin/status/network/preview")
  async def set_network_off(request: Request, network: str = Form(), off: int = Form()):
    if network not in ("lan", "internet"):
      text = "Choose Local or Internet."
      return (
        _preview(error=text)
        if _previewing(request)
        else _status_page(request, text, 400)
      )
    net = Network.LAN if network == "lan" else Network.INTERNET
    if _previewing(request):
      name = "Local" if net is Network.LAN else "Internet"
      if off:
        return _preview(
          nothing=(
            "This immediately disconnects everyone using apps on your local network."
            if net is Network.LAN
            else "This immediately disconnects everyone using apps over the internet, "
            "including direct connections, sources and the relay."
          )
          + " This admin page stays reachable. Saved access is kept."
        )
      return _preview(
        *gw.grant_view.test_network_on(net),
        nothing=f"No active route has a grant covering {name}, so no one gets in yet.",
      )
    setting = "local_off" if net is Network.LAN else "internet_off"
    store.set_setting(setting, "1" if off else "")
    log.info("%s=%s", setting, bool(off))
    return await _pushed(request, "/admin/status", _status_page)

  def _new_route_page(request, error="", status=200, form=None):
    return _admin_page(
      request,
      "route_new.html",
      status,
      title="Add a route",
      back="/admin/apps",
      here="/admin/apps",
      error=error,
      form=form or {},
      domains=[store.sign_in_domain] if store.sign_in_domain else [],
    )

  @admin.get("/admin/icons/{app_id}")
  async def admin_icon(app_id: str):
    return await gw.icon_response(app_id)

  @admin.get("/admin/routes/new")
  async def admin_new_route(request: Request):
    return _new_route_page(request)

  def _registered(app, host):
    # A stale form must not act on a new owner of the same hostname.
    found = routes.loaded().get(app)
    return found and host != gw.auth_host and found.routes.get(host)

  @admin.post("/admin/routes/paused")
  @admin.post("/admin/routes/paused/preview")
  async def set_paused(
    request: Request,
    app: str = Form(),
    host: str = Form(""),
    paused: int = Form(),
    detail: bool = Form(False),
  ):
    if not _registered(app, host):
      text = "This route has changed. Reload the page."
      return (
        _preview(error=text) if _previewing(request) else _apps_page(request, text, 400)
      )
    if _previewing(request):
      return _preview(gw.grant_view.test_switch(app, host, paused=bool(paused)))
    store.set_paused(app, host, bool(paused))
    log.info("admin set paused=%s host=%s app=%s", bool(paused), host, app)
    return await _pushed(request, f"/admin/apps/{host}" if detail else "/admin/apps")

  @admin.post("/admin/routes/forget")
  async def forget_route(request: Request, app: str = Form(), host: str = Form("")):
    if _registered(app, host):
      return _apps_page(request, f"{host} is routed again. Its grants are in use.", 400)
    store.forget_host(app, host)
    log.info("admin forgot host=%s app=%s", host, app)
    return _done("/admin/apps")

  @admin.post("/admin/routes")
  async def add_route(
    request: Request,
    subdomain: str = Form(""),
    domain: str = Form(""),
    address: str = Form(""),
    port: int = Form(0),
    scheme: str = Form("http"),
    lan: str = Form(""),
  ):
    sub, address = subdomain.strip().lower(), address.strip().strip("[]")
    host = f"{sub}.{domain}"
    try:
      if domain not in store.domains:
        raise ValueError("Choose one of this gateway's domains.")
      if "." in sub or not apps.host_ok(sub, domain):
        raise ValueError(
          "A name is letters, digits and dashes, such as nas or tv-media."
        )
      if (nearest := store.domain_of(host)) != domain:
        raise ValueError(
          f"{host} is under {nearest}, another of this gateway's domains. "
          "Add the route under that one."
        )
      if domain != store.sign_in_domain:
        raise ValueError(
          "Choose the sign-in domain. Secondary domains cannot serve routes yet."
        )
      if what := gw.reserved(host):
        raise ValueError(f"{host} is {what}'s name.")
      if existing := store.route(host):
        raise ValueError(f"{host} already goes to {existing['app']}.")
      if problem := apps.upstream_problem(address, port):
        raise ValueError(problem)
      if scheme not in ("http", "https"):
        raise ValueError("A scheme is http or https.")
    except ValueError as e:
      form = {
        "subdomain": subdomain,
        "domain": domain,
        "address": address,
        "port": port,
        "scheme": scheme,
        "lan": lan,
      }
      return _new_route_page(request, str(e), 400, form)
    store.put_route(host, apps.OWN + sub, domain, address, port, scheme, None, "admin")
    if lan:
      gw.policy.create(Grant(apps.OWN + sub, host, None, db.Scope.LAN, Level.PASS))
    return await _pushed(request, f"/admin/apps/{host}")

  @admin.post("/admin/routes/delete")
  async def delete_route(request: Request, app: str = Form(), host: str = Form("")):
    route = _registered(app, host)
    if not route:
      return _apps_page(request, "This route has changed. Reload Apps.", 400)
    if route.made_by in _kelso_makers(store.tokens()):
      return _apps_page(
        request,
        "Kelso manages these routes. You can pause them here. "
        "For a stale route, run `kelso route remove <subdomain> --provider <tag>` on the host that registered it.",
        400,
      )
    with store._tx():
      removed = store.delete_route(host)
      if removed and app.startswith(apps.OWN):
        store.forget_app(app)
    kelsod.clear_cache(app)
    return await _pushed(request, "/admin/apps")

  def _domain_accounts_page(request, error="", status=200, add=None):
    saved = store.grants()
    return _admin_page(
      request,
      "domain_accounts.html",
      status,
      title="People",
      here=ACCOUNTS,
      error=error,
      rows=store.domain_accounts(),
      anyone_grants=sum(g["account"] is None and not g["all_accounts"] for g in saved),
      member_grants=sum(g["all_accounts"] for g in saved),
      add=add,
    )

  @admin.get(ACCOUNTS)
  async def admin_domain_accounts(request: Request):
    return _domain_accounts_page(request)

  def _domain_account_page(request, aid, error="", status=200, password_link=""):
    domain_account = store.domain_account(aid)
    if not domain_account:
      return _domain_accounts_page(
        request, "That domain account no longer exists.", 404
      )
    return _admin_page(
      request,
      "domain_account.html",
      status,
      title=domain_account["username"],
      here=ACCOUNTS,
      back=ACCOUNTS,
      error=error,
      domain_account=domain_account,
      grants=gw.grant_view.rows(aid),
      members=[row for row in gw.grant_view.rows("all") if row.editable],
      anyone=[row for row in gw.grant_view.rows(None) if row.editable],
      targets=_targets(routes.loaded()),
      browsers=store.domain_account_sessions(aid),
      password_link=password_link,
      link_expires=store.password_link_expires(aid),
    )

  @admin.get(ACCOUNTS + "/anyone")
  @admin.get(ACCOUNTS + "/all")
  async def admin_group(request: Request):
    members = request.url.path.endswith("/all")
    return _admin_page(
      request,
      "group.html",
      title="All domain accounts" if members else "Anyone",
      group="all" if members else "anyone",
      here=ACCOUNTS,
      back=ACCOUNTS,
      grants=gw.grant_view.rows("all" if members else None),
      targets=_targets(routes.loaded()),
    )

  @admin.get(ACCOUNTS + "/{aid}")
  async def admin_domain_account(request: Request, aid: int):
    return _domain_account_page(request, aid, password_link=_shown_once(request))

  def _did(what, aid, *more):
    found = store.domain_account(aid)
    name = found["username"] if found else aid
    log.info("admin %s domain_account=%s%s", what, name, "".join(f" {m}" for m in more))

  def _needs_sign_in_host() -> None:
    if not gw.auth_host:
      raise ValueError(
        "Add a domain on Settings first: people set their password on its sign-in host."
      )

  def _show_password_link(request, aid, token) -> RedirectResponse:
    link = f"{apps.origin(gw.auth_host)}/set-password?token={token}"
    return _show_once(request, f"{ACCOUNTS}/{aid}", link)

  @admin.post(ACCOUNTS)
  async def add_domain_account(
    request: Request, username: str = Form(""), name: str = Form("")
  ):
    username, name = username.strip().lower(), name.strip()
    try:
      _needs_sign_in_host()
      if not USERNAME.fullmatch(username):
        raise ValueError(
          "A username is up to 32 lowercase letters, digits, dots, dashes or _."
        )
      aid = store.add_domain_account(username, name[:100])
    except ValueError as e:
      form = {"username": username, "name": name}
      return _domain_accounts_page(request, str(e), 400, add=form)
    token = store.new_password_link(aid)
    _did("added and issued a set password link for", aid)
    await gw.push()
    return _show_password_link(request, aid, token)

  @admin.post(ACCOUNTS + "/{aid}/password")
  async def reset_password(request: Request, aid: int):
    if not store.domain_account(aid):
      return _domain_account_page(request, aid)
    try:
      _needs_sign_in_host()
    except ValueError as e:
      return _domain_account_page(request, aid, str(e), 400)
    token = store.reset_password(aid)
    _did("signed out and issued a set password link for", aid)
    return _show_password_link(request, aid, token)

  @admin.post(ACCOUNTS + "/{aid}/active")
  async def set_active(aid: int, active: int = Form(), back: str = Form("")):
    store.set_active(aid, bool(active))
    _did("activated" if active else "deactivated", aid)
    await gw.push()
    return _done(back if back == f"{ACCOUNTS}/{aid}" else ACCOUNTS)

  @admin.post(ACCOUNTS + "/{aid}/end")
  async def end_domain_account_sessions(aid: int):
    store.end_domain_account_sessions(aid)
    _did("ended the sessions of", aid)
    return _done(f"{ACCOUNTS}/{aid}")

  @admin.post(ACCOUNTS + "/{aid}/delete")
  async def delete_domain_account(aid: int):
    _did("deleted", aid)
    store.delete_domain_account(aid)
    await gw.push()
    return _done(ACCOUNTS)

  def _relay_ips():
    return caa_setup.relay_ips(
      store.settings.get("relay_address", ""), store.settings.get("relay_ipv6", "")
    )

  def _relay_slots() -> int:
    return ((gw.frontend.status or {}).get("relay") or {}).get("slots") or 1024

  def _domain_certificate(known, name) -> dict:
    certificates = {c["name"]: c for c in known.get("certificates") or []}
    # One being set up has its own row, though nothing is routed under it yet.
    rows = [*store.domains, *gw.setting_up]
    # Its wildcard, and any for names further under it.
    return _certificate_summary(
      {f"*.{name}": certificates.get(f"*.{name}", {})}
      | {
        n: c
        for n, c in certificates.items()
        if store.domain_of(n.removeprefix("*."), rows) == name
      }
    )

  def _settings_page(
    request,
    error="",
    status=200,
    new_key="",
    relay_form=None,
    template="settings.html",
    **more,
  ):
    known = gw.known()
    self_signed = bool(known.get("self_signed"))
    relay_build = _relay_build(cfg.kelso_source, cfg.kelso_commit)
    saved_relay = store.settings.get("relay_address", "")
    relay_form = relay_form or {}
    raw_relay_status = known.get("relay")
    relay_status = (
      raw_relay_status
      if saved_relay
      and raw_relay_status
      and raw_relay_status.get("address") == saved_relay
      else None
    )
    names = (relay_status or {}).get("names") or []
    looked_up = {d["name"]: d for d in known.get("domains") or []}
    routed = collections.Counter(store.domain_of(row["host"]) for row in store.routes())
    domains = []
    expected = {a.content for a in _relay_ips()}
    configured = store.domains | gw.setting_up
    for name in sorted(configured):
      found = looked_up.get(name, {})
      web_dns = found.get("web_dns") or {}
      enabled = configured[name].relay
      domains.append(
        {
          "name": name,
          "setting_up": name in gw.setting_up,
          "enabled": enabled,
          "drift": not self_signed
          and enabled
          and expected
          and web_dns.get("name")
          and not web_dns.get("error")
          and set(web_dns["addresses"]) != expected,
          "certificate": _domain_certificate(known, name),
          "caa": found.get("caa", ""),
          "caa_problem": found.get("caa_problem", ""),
          "caa_value": found.get("caa_value", ""),
          "caa_record": found.get("caa_record", ""),
          "web_dns": found.get("web_dns"),
          "lan_dns": found.get("lan_dns"),
          "routes": routed[name],
        }
      )
    rows = {d["name"]: d for d in domains}
    certificates = [
      c | {"domain": rows.get(store.domain_of(c["name"].removeprefix("*."), rows))}
      for c in known.get("certificates") or []
    ]
    # A domain the frontend reports no certificate for still shows its CAA record.
    held = {c["domain"]["name"] for c in certificates if c["domain"]}
    certificates += [
      {"name": f"*.{name}", "ready": False, "error": "", "domain": d}
      for name, d in rows.items()
      if name not in held and not d["setting_up"]
    ]
    covered = template != "settings.html"
    return _admin_page(
      request,
      template,
      status,
      title="Settings",
      certificates=certificates,
      here="/admin/settings",
      error=error if covered else error or gw.frontend.error,
      sign_in_problem=gw.sign_in_problem,
      settings=store.settings,
      auth_host=gw.auth_host,
      domains=domains,
      # Shown until no domain is waiting, so a Refresh meanwhile keeps it.
      # Behind a step of Add domain it is covered, so it is kept for Settings.
      setup_failed=[
        (name, why if gw.setting_up or covered else gw.setup_failed.pop(name))
        for name, why in sorted(gw.setup_failed.items())
      ],
      acme_problem=known.get("acme_problem", ""),
      tokens=store.tokens(),
      new_key=new_key,
      scopes=SCOPES,
      # The frontend ends TLS on the admin listener and passes plain HTTP on.
      admin_url=f"https://{request.url.netloc}",
      acme_account=known.get("acme_account", ""),
      relay_set=bool(saved_relay),
      relay_slots=_relay_slots(),
      relay_address=relay_form.get("address", saved_relay),
      relay_ipv6=relay_form.get("ipv6", store.settings.get("relay_ipv6", "")),
      relay_limit=relay_form.get("limit", store.settings.get("relay_limit", "")),
      relay_key=store.settings["relay_key"],
      relay_build=relay_build,
      relay_command=relay_build
      and _relay_command(relay_build, store.settings["relay_key"]),
      self_signed=self_signed,
      relay_status=relay_status,
      relay_problems=[
        (n["name"], problem) for n in names if (problem := _relay_problem(n))
      ],
      relay_since=_timestamp((relay_status or {}).get("since")),
      sources=store.sources(),
      origin_service=f"https://{_url_host(request.url.hostname)}:443",
      frontend=gw.frontend,
      **more,
    )

  @admin.get("/admin/manual")
  async def admin_manual(request: Request):
    return _admin_page(request, "manual.html", title="Manual")

  @admin.get("/admin/settings")
  async def admin_settings(request: Request):
    return _settings_page(request, new_key=_shown_once(request))

  @admin.post("/admin/tokens")
  async def add_token(
    request: Request,
    name: str = Form(""),
    address: str = Form(""),
    scope: str = Form("routes"),
  ):
    name, address = name.strip(), address.strip()
    try:
      if not TOKEN_NAME.fullmatch(name):
        raise ValueError(
          "A token's name is up to 40 letters, digits, dots, dashes or _."
        )
      if scope not in SCOPES:
        raise ValueError(f"A token may {', or '.join(SCOPES.values())}.")
      if address and scope != "routes":
        raise ValueError("Only a token that adds routes has a kelso host's address.")
      if address:
        await kelsod.host_apps(address)
      key = store.add_token(name, address, scope)
    except (ValueError, RuntimeError) as e:
      return _settings_page(request, str(e), 400)
    log.info("token added name=%s address=%s scope=%s", name, address, scope)
    return _show_once(request, "/admin/settings", key)

  @admin.post("/admin/tokens/{tid}/delete")
  async def delete_token(tid: str):
    store.delete_token(tid)
    return _done("/admin/settings")

  def _domain_problem(name: str) -> str:
    """Why name cannot be added as a domain; empty when it can."""
    if "." not in name or not apps.SUBDOMAIN.fullmatch(name) or len(name) > 240:
      return "A domain is a name such as example.com or apps.example.com."
    if what := gw.reserved(name):
      return f"{name} is {what}'s name, so it cannot be a domain."
    # The route would change domain under its app: lose or gain sign-in, and
    # no longer be the route kelso registered.
    if taken := store.routes_taken_by(name):
      one = len(taken) == 1
      return (
        f"{', '.join(taken)} {'is' if one else 'are'} already routed under "
        f"another domain. Remove {'it' if one else 'them'} first, then add "
        f"{'it' if one else 'them'} under {name}."
      )
    return ""

  # Two confirmations must not both read the old DNS and then overwrite each other.
  changing_dns = asyncio.Lock()

  def dns_change(action):
    @wraps(action)
    async def change(request, **fields):
      if changing_dns.locked():
        return _settings_page(
          request, "Another DNS change is in progress. Try again when it finishes.", 409
        )
      async with changing_dns:
        return await action(request, **fields)

    return change

  # A self-signed gateway has no CA to prove a domain to, so no token either.
  @admin.post("/admin/domains")
  async def add_domain(request: Request, name: str = Form("")):
    name = name.strip().lower().rstrip(".")
    if not (gw.frontend.status or {}).get("self_signed"):
      return _settings_page(
        request, "Add domain starts with the domain's Cloudflare token.", 400
      )
    if problem := _domain_problem(name):
      return _settings_page(request, problem, 400)
    store.put_domain(name, "")
    log.info("domain set name=%s", name)
    return await _pushed(request, "/admin/settings", _settings_page)

  # By one-time id: when it ends, the token, and the zones it may change.
  offers: dict[str, tuple[float, str, list[Zone]]] = {}

  @admin.post("/admin/domains/token")
  async def check_token(request: Request, token: str = Form("")):
    token = token.strip()
    status = gw.frontend.status or {}
    try:
      if status.get("self_signed"):
        raise ValueError("This gateway's certificates are self-signed: no token.")
      if not token:
        raise ValueError(
          "A domain needs a Cloudflare API token that may edit its DNS records: "
          "the gateway proves it holds the domain with one to get its certificate."
        )
      if not status.get("acme_account"):
        why = status.get("acme_problem") or "it has not answered yet"
        raise ValueError(
          "This gateway has no account with its CA yet, and a domain's CAA "
          f"record names it. It asks again each minute. The CA said: {why}"
        )
      zones = await gw.cloudflare(token).zones()
    except (ValueError, Failed) as e:
      return _settings_page(request, str(e), 400)
    now = time.time()
    for old in [o for o, (ends, *_) in offers.items() if ends < now]:
      del offers[old]
    offer = secrets.token_urlsafe(16)
    offers[offer] = (now + OFFER_SECONDS, token, zones)
    return _done(f"/admin/domains/new/{offer}")

  async def _dns_plan(
    client, zone, name, target, issuer="", account="", *, enabling=False
  ):
    listed = await client.caa(zone, name) if issuer else []
    previous = _relay_ips() if target is not None else None
    addresses = await client.addresses(zone, name) if previous else []
    return caa_setup.make_plan(
      name,
      zone,
      listed,
      issuer,
      account,
      addresses=addresses,
      target=target,
      previous=previous,
      universal_ssl=await client.universal_ssl(zone) if issuer or enabling else None,
    ), listed

  async def _new_domain_page(
    request,
    offer: str,
    zone: str,
    prefix: str,
    relay: bool,
    confirmed: str | None = None,
    *,
    check: bool = True,
  ):
    """Add domain after the token: the form for a name, then with check what
    setting it up would change, done too if confirmed is the digest of it."""
    ends, token, zones = offers.get(offer, (0, "", []))
    if ends < time.time():
      offers.pop(offer, None)
      return _settings_page(
        request,
        "That step was used already or is more than ten minutes old. If the "
        "domain is not under Domains, start Add domain again.",
        410,
      )
    zone = zone or (zones[0].name if len(zones) == 1 else "")
    prefix = prefix.strip().lower().strip(".")
    shown = {
      "relay": relay,
      "offer": offer,
      "zones": zones,
      "zone": zone,
      "prefix": prefix,
      "replaces": False,
    }

    def page(error="", status=200, **context):
      return _settings_page(
        request,
        error,
        status,
        template="domain_new.html",
        **{"plan": None, "web": None, "adding": ""} | shown | context,
      )

    held = next((z for z in zones if z.name == zone), None)
    if not check:
      return page()
    if held is None:
      return page("Choose one of the token's zones." if zone else "")
    name = f"{prefix}.{zone}" if prefix else zone
    replaces = name in store.domains
    if problem := "" if replaces else _domain_problem(name):
      return page(problem, 400)
    if name in gw.setting_up:
      return page(f"{name} is being set up already.", 400)
    issuer, account, problem = await gw.lookups.ca(gw.frontend.status or {})
    if problem:
      return page(f"{problem[0].upper()}{problem[1:]}.", 400)
    client = gw.cloudflare(token)
    try:
      enabled = store.domains[name].relay if replaces else relay and bool(_relay_ips())
      plan, _ = await _dns_plan(
        client, held, name, _relay_ips() if enabled else None, issuer, account
      )
      shown |= {"plan": plan, "adding": name, "replaces": replaces, "enabled": enabled}
      if confirmed is None:
        return page(web=await gw.lookups.web(f"{lookups.PROBE}.{name}"))
      if confirmed != plan.digest:
        why = "The Cloudflare plan changed after you saw it, so nothing was done."
        return page(why, 409, web=await gw.lookups.web(f"{lookups.PROBE}.{name}"))
      # Taken before anything is written, so that OK pressed twice writes once.
      if offers.pop(offer, None) is None:
        return _done("/admin/settings#domains")
      if not plan.done:
        await caa_setup.write(client, plan)
        log.info("DNS records set domain=%s", name)
    except Failed as e:
      if confirmed is not None:
        offers.setdefault(offer, (ends, token, zones))
      return page(str(e), 502, plan=None)
    if replaces:
      store.put_domain(name, token, enabled)
      log.info("domain token replaced name=%s", name)
    else:
      gw.setup_failed.pop(name, None)
      gw.setting_up[name] = db.Domain(token, enabled)
      log.info("domain being set up name=%s", name)
    return await _pushed(request, "/admin/settings#domains", _settings_page)

  @admin.get("/admin/domains/new/{offer}")
  async def new_domain(
    request: Request,
    offer: str,
    zone: str = "",
    prefix: str = "",
    relay: bool = False,
    check: bool = False,
  ):
    return await _new_domain_page(request, offer, zone, prefix, relay, check=check)

  @admin.post("/admin/domains/new/{offer}")
  @dns_change
  async def set_up_domain(
    request: Request,
    offer: str,
    zone: str = Form(""),
    prefix: str = Form(""),
    relay: bool = Form(False),
    plan: str = Form(""),
  ):
    return await _new_domain_page(request, offer, zone, prefix, relay, plan)

  # Reads only: nothing is written and no certificate is asked for.
  @admin.post("/admin/domains/recheck")
  async def recheck_domains(request: Request):
    log.info("domains rechecked")
    await gw.look_up(afresh=True)
    return _done("/admin/settings#domains")

  @admin.post("/admin/domains/{name}/retry")
  async def retry_certificate(request: Request, name: str):
    if name not in store.domains:
      return _settings_page(
        request, f"{name} is not one of this gateway's domains.", 404
      )
    status = gw.frontend.status or {}
    if not status.get("self_signed"):
      issuer, account, problem = await gw.lookups.ca(status)
      # The CA would refuse, and it allows few failures.
      problem = problem or await gw.lookups.caa_problem(f"*.{name}", issuer, account)
      if problem:
        return _settings_page(
          request,
          f"No certificate was asked for, because {name}'s CAA record is not in "
          f"place: {problem}. Rewrite DNS records, in its row, fixes it.",
          409,
        )
    log.info("certificate retried domain=%s", name)
    try:
      await asyncio.to_thread(
        gw.frontend.call, "POST", "/certificates/retry", {"domain": name}
      )
    except (frontend.Unreachable, frontend.Refused) as e:
      return _settings_page(request, f"No certificate was asked for: {e}", 502)
    await asyncio.to_thread(gw.frontend.refresh_status)
    return _done("/admin/settings#domains")

  async def _caa_page(request, name, confirmed: str | None = None):
    """What name's CAA record needs, done too if confirmed is the digest of it."""

    def page(error="", status=200, **context):
      return _admin_page(
        request,
        "caa.html",
        status,
        title=f"DNS records for {name}",
        here="/admin/settings",
        back="/admin/settings#domains",
        error=error,
        **{
          "plan": None,
          "applied": False,
          "public": "",
          "public_problem": "",
          "node": "",
        }
        | context,
      )

    if name not in store.domains:
      return _settings_page(
        request, f"{name} is not one of this gateway's domains.", 404
      )
    status, token = gw.frontend.status or {}, store.domains[name].token
    if why := caa_setup.refusal(bool(status.get("self_signed")), token):
      return page(why, 400)
    issuer, account, problem = await gw.lookups.ca(status)
    if problem:
      return page(f"{problem[0].upper()}{problem[1:]}.", 400)

    client = gw.cloudflare(token)
    try:
      zone = await client.zone(name)
      plan, listed = await _dns_plan(
        client,
        zone,
        name,
        _relay_ips() if store.domains[name].relay else None,
        issuer,
        account,
      )
      step = caa_setup.step(confirmed, plan)
      if step is caa_setup.Step.APPLY:
        await caa_setup.write(client, plan)
    except Failed as e:
      return page(str(e), 502)

    shown = {"plan": plan}
    if step is caa_setup.Step.APPLY or plan.done or plan.add:
      try:
        node, records = await gw.lookups.public_caa(name)
      except (Unread, Wrong) as e:
        shown["public_problem"] = str(e)
      else:
        state, extra = caa_setup.public_state(
          name, node, records, listed, issuer, account
        )
        shown |= {"public": state.name, "extra": extra, "node": node}
    match step:
      case caa_setup.Step.SHOW:
        return page(**shown)
      case caa_setup.Step.STALE:
        why = "The Cloudflare plan changed after you saw it, so nothing was done."
        return page(why, 409, **shown)
      case caa_setup.Step.APPLY:
        log.info(
          "DNS records set domain=%s added=%s changed=%s removed=%s wildcard_added=%d wildcard_removed=%d",
          name,
          plan.ours if plan.add else "-",
          f"{plan.change.says} to {plan.ours}" if plan.change else "-",
          ", ".join(str(r.record.says) for r in plan.remove) or "-",
          len(plan.publish),
          len(plan.withdraw),
        )
        await gw.look_up(afresh=True, domain=name)
        certificate = _domain_certificate(gw.known(), name)
        return page(applied=True, certificate=certificate, **shown)

  @admin.get("/admin/domains/{name}/caa")
  async def caa_preview(request: Request, name: str):
    return await _caa_page(request, name)

  @admin.post("/admin/domains/{name}/caa")
  @dns_change
  async def set_caa(request: Request, name: str, plan: str = Form("")):
    return await _caa_page(request, name, plan)

  async def _relay_changes(request, title, fields, domains, target, confirmed):
    plans = []
    written = []
    try:
      for name, domain in sorted(domains.items()):
        client = gw.cloudflare(domain.token)
        zone = await client.zone(name)
        plan, _ = await _dns_plan(
          client, zone, name, target, enabling=bool(target) and not domain.relay
        )
        plans.append((client, plan))
      digest = caa_setup.digest(
        [request.url.path, fields, [p.digest for _, p in plans]]
      )
      if confirmed != digest:
        return _admin_page(
          request,
          "caa.html",
          409 if confirmed else 200,
          title=title,
          here="/admin/settings",
          back="/admin/settings#domains",
          plans=[p for _, p in plans],
          fields=fields,
          digest=digest,
          error="The Cloudflare plan changed after you saw it, so nothing was done."
          if confirmed
          else "",
        )
      for client, plan in plans:
        name = plan.domain
        if not plan.done:
          await caa_setup.write(client, plan)
          written.append(plan.domain)
    except Failed as e:
      changed = (
        f" DNS changed for {', '.join(written)}. Save again to finish."
        if written
        else ""
      )
      return _settings_page(request, f"{name}: {e}{changed}", 502, relay_form=fields)

  @admin.post("/admin/domains/{name}/relay")
  @dns_change
  async def domain_relay(
    request: Request, name: str, enabled: bool = Form(), plan: str = Form("")
  ):
    domain = store.domains.get(name)
    self_signed = (gw.frontend.status or {}).get("self_signed")
    if not domain or not _relay_ips() or (not domain.token and not self_signed):
      return _settings_page(
        request, "Choose a domain with a DNS token and save a relay address first.", 400
      )
    if enabled != domain.relay:
      title = f"Turn the relay {'on' if enabled else 'off'} for {name}?"
      if not self_signed and (
        page := await _relay_changes(
          request,
          title,
          {"enabled": str(enabled)},
          {name: domain},
          _relay_ips() if enabled else [],
          plan,
        )
      ):
        return page
      store.put_domain(name, domain.token, enabled)
      log.info("domain relay set name=%s enabled=%s", name, enabled)
      gw.lookups.expire(name)
    return await _pushed(request, "/admin/settings#domains", _settings_page)

  @admin.post("/admin/domains/delete")
  @dns_change
  async def delete_domain(request: Request, name: str = Form(), plan: str = Form("")):
    domain = (store.domains | gw.setting_up).get(name)
    if not domain:
      return _settings_page(
        request, f"{name} is not one of this gateway's domains.", 404
      )
    hosts = [
      row["host"] for row in store.routes() if store.domain_of(row["host"]) == name
    ]
    others = len(store.domains) > 1
    try:
      if hosts:
        raise ValueError(
          f"{name} still has routes: {', '.join(hosts)}. Remove them first, on "
          "Apps or with `kelso unload` for an app kelso runs."
        )
      if name == store.sign_in_domain and (others or store.sources()):
        raise ValueError(
          f"{name} is the sign-in domain. "
          + (
            "Set sign_in_domain in `kelso config` to another one first."
            if others
            else "Remove the sources first: their server names are under it."
          )
        )
    except ValueError as e:
      return _settings_page(request, str(e), 400)
    if (
      domain.relay
      and domain.token
      and _relay_ips()
      and not (gw.frontend.status or {}).get("self_signed")
    ):
      if page := await _relay_changes(
        request, f"Remove {name}?", {"name": name}, {name: domain}, [], plan
      ):
        return page
    if gw.setting_up.pop(name, None) is None:
      store.delete_domain(name)
    log.info("domain removed name=%s", name)
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/settings/relay")
  @dns_change
  async def set_relay(
    request: Request,
    address: str = Form(""),
    ipv6: str = Form(""),
    limit: str = Form(""),
    plan: str = Form(""),
  ):
    limit = limit.strip()
    most = _relay_slots()
    try:
      address, ipv6 = _relay_address(address, ipv6)
      if limit and not (limit.isdecimal() and 1 <= int(limit) <= most):
        raise ValueError(
          f"Connections at once is a number from 1 to {most}, or empty for all {most}."
        )
    except ValueError as e:
      return _settings_page(
        request,
        str(e),
        400,
        relay_form={"address": address, "ipv6": ipv6, "limit": limit},
      )
    enabled = {
      name: d
      for name, d in (store.domains | gw.setting_up).items()
      if d.relay and d.token
    }
    previous, target = _relay_ips(), caa_setup.relay_ips(address, ipv6)
    if (
      enabled
      and previous
      and target != previous
      and not (gw.frontend.status or {}).get("self_signed")
    ):
      if page := await _relay_changes(
        request,
        "Change the relay address?",
        {"address": address, "ipv6": ipv6, "limit": limit},
        enabled,
        target,
        plan,
      ):
        return page
    with store._tx():
      store.set_setting("relay_address", address)
      store.set_setting("relay_ipv6", ipv6)
      store.set_setting("relay_limit", limit)
    if target != previous:
      gw.lookups.expire()
    log.info("relay set address=%s limit=%s", address, limit or "-")
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/settings/relay-key")
  async def new_relay_key(request: Request):
    store.new_relay_key()
    log.info("relay key replaced")
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/sources")
  async def add_source(
    request: Request,
    name: str = Form(""),
    peer: str = Form(""),
    address_header: str = Form(""),
  ):
    name, peer, header = name.strip(), peer.strip(), address_header.strip()
    try:
      if not TOKEN_NAME.fullmatch(name):
        raise ValueError(
          "Use 1 to 40 letters, digits, dots, dashes or _ for the source name."
        )
      if not store.sign_in_domain:
        raise ValueError(
          "Add a domain first. The Origin Server Name goes under the sign-in domain."
        )
      try:
        ip = ipaddress.ip_address(peer)
      except ValueError:
        raise ValueError(
          "Enter one IPv4 or IPv6 address for the expected peer."
        ) from None
      if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
      if (
        "%" in peer
        or ip.is_unspecified
        or ip.is_multicast
        or str(ip) == "255.255.255.255"
      ):
        raise ValueError("Enter one peer address without a zone or subnet.")
      low = header.lower()
      if low not in ("x-forwarded-for", "x-real-ip") and (
        apps.take_problem(header) or low.startswith("sec-") or low in REQUEST_HEADERS
      ):
        raise ValueError(
          "Use a dedicated visitor IP header such as X-Visitor-IP or X-Forwarded-For."
        )
      store.add_source(name, str(ip), header)
    except ValueError as e:
      return _settings_page(
        request,
        status=400,
        source_form=dict(name=name, peer=peer, header=header, error=str(e)),
      )
    log.info("source added name=%s peer=%s", name, ip)
    return await _pushed(request, "/admin/settings#sources", _settings_page)

  @admin.post("/admin/sources/delete")
  async def delete_source(request: Request, name: str = Form()):
    store.delete_source(name)
    log.info("source removed name=%s", name)
    return await _pushed(request, "/admin/settings#sources", _settings_page)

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
      store.set_setting(name, value)
    return _done("/admin/settings")

  @admin.post("/admin/theme")
  async def set_theme(theme: str = Form(""), next: str = Form("")):
    if theme in themes.THEMES:
      store.set_setting("theme", theme)
    return _done(local_path(next) or "/admin/status")

  return admin
