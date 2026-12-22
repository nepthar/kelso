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
from typing import Literal, NamedTuple

import api
import db
import frontend
import metrics
import rules
import themes
import throttle
import web
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from grants import Choice, GrantChange, Preview
from paths import local_path
from policy import Network
from presentation import STATIC

import apps

log = logging.getLogger("kelso.gw")
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
TOKEN_NAME = re.compile(r"[A-Za-z0-9._-]{1,40}")
RELAY_ADDRESS = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9][a-z0-9.-]*):([0-9]{1,5})")
BOUNCER_SOURCE = (
  "https://github.com/nepthar/kelso.git#latest:apps/net.klso.kelso-gw.klso/fe/bouncer"
)
VIA = {"direct": "direct", "relay": "relay", "web": "web gateway"}
ACCOUNTS = "/admin/domain-accounts"
LISTS = ("addresses", "hosts", "methods")
SCOPES = {
  "routes": "add and remove routes",
  "look": "see live requests and rules",
  "rules": "see live requests, and add and end rules",
}


class RouteGroup(NamedTuple):
  title: str
  note: str
  empty: str
  apps: list[apps.App]


def _done(to: str) -> RedirectResponse:
  return RedirectResponse(to, status_code=303)


# One answer for a domain's certificates, its own two and any for names further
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


def _relay_address(address: str, domains) -> str:
  address = address.strip().lower()
  if not address or address in domains:
    return address
  if ":" not in address:
    raise ValueError(
      "A relay address without a port must be one of this gateway’s domains"
      + (f": {', '.join(sorted(domains))}." if domains else ", and it has none yet.")
    )
  found = RELAY_ADDRESS.fullmatch(address)
  if not found or not 0 < int(found[2]) < 65536 or not _ip_ok(found[1]):
    raise ValueError(
      "A relay address is its host name or IP address and port, such as "
      "relay.example.net:43010."
    )
  return address


# Host networking, so the relay sees each visitor's own address.
# Binding ports under 1024 needs NET_BIND_SERVICE.
def _relay_command(key: str) -> str:
  return (
    f'docker build -t bouncer "{BOUNCER_SOURCE}" &&\n'
    "{ docker rm -f bouncer-relay 2>/dev/null || true; } &&\n"
    "docker run -d --name bouncer-relay --restart unless-stopped --network host \\\n"
    "  --user 0:0 --cap-drop ALL --cap-add NET_BIND_SERVICE --read-only \\\n"
    f"  -e BOUNCER_KEY={key} \\\n  bouncer"
  )


def _ip_ok(host: str) -> bool:
  if not host.startswith("["):
    return True
  try:
    ipaddress.IPv6Address(host[1:-1])
  except ValueError:
    return False
  return True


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
}


def _requests(found: list[dict]) -> list[dict]:
  return [
    {
      "time": r["time"],
      "address": r["client"],
      # What a rule on this visitor should name.
      "block": throttle.address_key(r["client"]),
      "blockable": r["blockable"],
      "from": "LAN"
      if r["origin"] == "lan"
      # Docker's port mapping: the household and the internet share its address.
      else "LAN or internet, direct"
      if r["via"] == "direct" and not r["blockable"]
      else f"internet, {VIA.get(r['via'], r['via'])}",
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


# Why the relay turned a connection away, in the operator's words. Reasons not
# named here are counted together.
TURNED_AWAY = {
  "full": (
    "Over your limit",
    "Every connection you allow at once was in use. Raise the limit if these"
    " were people you know.",
  ),
  "address-limit": (
    "Too many from one address",
    "One address held 48 connections, or had 16 still starting.",
  ),
  "unknown-name": (
    "Asked for a name not served here",
    "Usually scanners trying this address under other names.",
  ),
  "no-hostname": (
    "Asked for a name not served here",
    "Usually scanners trying this address under other names.",
  ),
}
STALLED = ("Stalled, or cut off", "Connected, then sent nothing in time.")


def _internet(known: dict, settings: dict, graph, day, active_rules) -> dict | None:
  """What Internet Routes and Status say of visitors from the internet, from
  `known`, the frontend's status, or {} when it has not answered. `day` is
  metrics.day. None when no relay is set."""
  if not settings.get("relay_address"):
    return None
  relay = known.get("relay") or {}
  names = relay.get("names") or []
  slots = relay.get("slots") or 0
  ceiling = int(settings.get("relay_limit") or 0) or slots
  # A relay with fewer slots than the saved limit applies its own.
  if slots:
    ceiling = min(ceiling, slots)
  off = bool(settings.get("internet_off"))
  closing = (relay.get("admission") or {}).get("close", False)
  if off:
    state, tone, why = "Off", "danger", "You turned internet access off."
  elif not relay:
    state, tone, why = "Unknown", "attention", "The frontend has not answered yet."
  elif not relay.get("connected"):
    state, tone = (
      ("Not connected", "danger") if relay.get("error") else ("Connecting", "attention")
    )
    why = relay.get("error") or ""
  elif closing:
    state, tone, why = "Closed", "attention", "No host has its Internet switch on."
  else:
    state, tone, why = "Open", "ok", ""
  away = {label: [0, hint] for label, hint in (TURNED_AWAY["full"], STALLED)}
  # `day` is the last 24 hours, from kelso; without it, since the frontend started.
  for reason, n in (day[1] if day else relay.get("closed") or {}).items():
    label, hint = TURNED_AWAY.get(reason, STALLED)
    away.setdefault(label, [0, hint])[0] += n
  return {
    "state": state,
    "tone": tone,
    "why": why,
    "connected": bool(relay.get("connected")) and not off,
    "address": relay.get("address") or settings["relay_address"],
    # Where the relay sees this gateway connect from.
    "seen_from": relay.get("seen_from") or "",
    "since": _timestamp(relay.get("since")),
    "active": relay.get("active", 0),
    "ceiling": ceiling,
    "served": sum(n["relay"] == "accepted" for n in names),
    "offered": len(names),
    "rules": active_rules,
    "blocked": day[0] if day else known.get("blocked", 0),
    "day": bool(day),
    "last_blocked": max(
      (_timestamp(r.get("last")) or 0 for r in known.get("rules") or []), default=0
    ),
    "away": [(label, n, hint) for label, (n, hint) in away.items()],
    "started": _timestamp(known.get("started_at")),
    "graph": graph,
  }


def build_admin(gw) -> FastAPI:
  app_web = gw.web
  app_web.templates.env.globals["duration_labels"] = rules.DURATION_LABELS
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
    if path.startswith("/api/"):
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
    if request.method == "POST":
      # Always https: the frontend ends TLS in front of this listener.
      if not app_web.same_origin(request, f"https://{request.headers.get('host')}"):
        return app_web.message(request, "This form was sent from another site.", 403)
    # Background refreshes must not keep the admin signed in.
    polling = path in ("/admin/live/requests", "/admin/status/now", "/admin/rules/test")
    cookie = request.cookies.get(app_web.admin_cookie)
    if path == "/admin/sign-in" or store.admin_session(cookie, slide=not polling):
      return await call_next(request)
    if polling:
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
    return (page or _routes_page)(request, problem, 502)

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
    response = RedirectResponse("/admin/sign-in", status_code=303)
    response.delete_cookie(app_web.admin_cookie, path="/", secure=True)
    return response

  @admin.get("/")
  @admin.get("/admin")
  async def admin_root():
    return RedirectResponse("/admin/status", status_code=303)

  @admin.get("/admin/status")
  @admin.get("/admin/status/now")
  async def admin_status(request: Request):
    partial = request.url.path.endswith("/now")
    now = time.time()
    return _admin_page(
      request,
      "status_now.html" if partial else "status.html",
      title="Status",
      frontend=gw.frontend,
      internet=_internet_now(now),
      lockdowns=len(gw.lockdowns.locked()),
      sessions=store.visitor_sessions(),
      checked=[
        (c, app) for c in gw.checks.clients() if (app := routes.by_host(c.host))
      ],
      minute=gw.metrics.minute(now),
      auth_log=list(gw.metrics.auth_log()),
      broken=gw.policy.broken(),
      # An app that is stopped has no routes either: only a person's grant says
      # someone expects to get in.
      orphaned=[
        o for o in gw.policy.orphans() if any(row.account is not None for row in o.rows)
      ],
    )

  @admin.get("/admin/live")
  async def admin_live(request: Request, show: rules.Show = "all"):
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
      history=await asyncio.to_thread(gw.metrics.history),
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
            "state": gw.policy.live_state(host, bool(gw.lockdowns.left(app.id))),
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

  def _internet_now(now):
    return _internet(
      {} if gw.frontend.unreachable else gw.known(),
      store.settings,
      gw.metrics.relay_graph(now),
      gw.metrics.day,
      len(rules.active(store)),
    )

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
        for shown, r in zip(_requests(rows), rows)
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

  def _route_groups(loaded_apps, tokens) -> list[RouteGroup]:
    by_maker: dict[str, list] = {}
    for app in sorted(loaded_apps.values(), key=lambda a: a.name):
      by_maker.setdefault(app.makers, []).append(app)
    groups = []
    addresses = {
      token["name"]: token["address"]
      for token in tokens
      if token["scope"] in ("routes", "all")
    }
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
        RouteGroup(
          name, note, "No routes made with this token.", by_maker.get(name, [])
        )
      )
    groups.append(
      RouteGroup(
        "Added here",
        "Routes added manually",
        "No manually added routes.",
        by_maker.get("admin", []),
      )
    )
    return groups

  # For each host on the internet: the ways in open to it, and what keeps
  # the others from it.
  def _ways_in(loaded_apps) -> dict[str, tuple[list[str], list[str]]]:
    if store.settings.get("internet_off"):
      return {}
    relay = gw.known().get("relay") or {}
    relay_err = "" if relay.get("connected") else (relay.get("error") or "")
    offered = {}
    for n in relay.get("names") or []:
      problem = _relay_problem(n)
      if problem == "pending" and relay_err:
        problem = f"not connected: {relay_err}"
      offered[n["name"]] = problem
    gateways = [f"web gateway {c['name']}" for c in store.connectors()]
    found = {}
    for app in loaded_apps.values():
      for host in app.routes:
        if not gw.policy.host(host).offered:
          continue
        reached = (
          ["direct connections"] if store.settings.get("direct_internet") else []
        )
        problems = []
        if store.settings.get("relay_address"):
          for name in [host, gw.auth_host]:
            if problem := offered.get(name, "not offered yet"):
              problems.append(f"the relay, for {name}: {problem}")
          if not problems:
            reached.append("the relay")
        found[host] = (reached + gateways, problems)
    return found

  def _kelso_makers(tokens):
    return {"kelso"} | {t["name"] for t in tokens if t["address"]}

  def _routes_page(request, error="", status=200, *, web=False):
    loaded_apps = routes.loaded()
    names, grant_rows = gw.policy.names(), gw.policy.rows()
    tokens = store.tokens()
    return _admin_page(
      request,
      "routes.html",
      status,
      title="Internet Routes" if web else "Local Routes",
      here="/admin/web-routes" if web else "/admin/routes",
      web=web,
      error=error or gw.frontend.error,
      groups=_route_groups(loaded_apps, tokens),
      kelso_makers=set() if web else _kelso_makers(tokens),
      route_access=store.route_settings,
      # Open to this network, but to no one on it.
      no_grants={
        host
        for host, hp in gw.policy.hosts.items()
        if hp.primary
        and not hp.paused
        and (hp.offered or not web)
        and not hp.open_on(Network.INTERNET if web else Network.LAN)
      },
      routed=sum(len(a.routes) for a in loaded_apps.values()),
      grant_rows=grant_rows,
      who=lambda host, network: gw.policy.who(host, network, names),
      networks=[Network.INTERNET] if web else list(Network),
      targets=_targets(loaded_apps),
      visitors=sorted(names.items(), key=lambda v: v[1]),
      orphans=[] if web else gw.policy.orphans(),
      auth_host=gw.auth_host,
      signs_in=store.signs_in,
      ways_in=_ways_in(loaded_apps) if web else {},
      internet=_internet_now(time.time()) if web else None,
      web_gateways=[c["name"] for c in store.connectors()] if web else [],
      direct_internet=bool(store.settings.get("direct_internet")),
      internet_off=bool(store.settings.get("internet_off")),
      lockdowns={
        key: (_lockdown_name(key, loaded_apps), math.ceil(left / 60))
        for key, left in gw.lockdowns.locked().items()
      },
      sign_in_key=throttle.SIGN_IN,
    )

  def _targets(loaded_apps):
    """The routes a grant can be for."""
    return sorted(
      (
        (a, r)
        for a in loaded_apps.values()
        for r in a.routes.values()
        if store.signs_in(r.host)
      ),
      key=lambda pair: pair[1].host,
    )

  def _web_routes_page(request, error="", status=200):
    return _routes_page(request, error, status, web=True)

  def _lockdown_name(key, loaded_apps) -> str:
    if key == throttle.SIGN_IN:
      return "Domain account sign-in"
    found = loaded_apps.get(key)
    return found.name if found else key

  @admin.post("/admin/lockdowns/lift")
  async def lift_lockdown(request: Request, key: str = Form()):
    gw.lockdowns.lift(key)
    if key != throttle.SIGN_IN:
      return await _pushed(request, "/admin/web-routes", _web_routes_page)
    return _done("/admin/web-routes")

  # Each change below is also answered at <its path>/preview: what it would do,
  # from the same form, without saving it.
  def _previewing(request) -> bool:
    return request.url.path.endswith("/preview")

  def _preview(request, *previews: Preview, error="", nothing=""):
    return app_web.page(
      request,
      "change.html",
      400 if error else 200,
      previews=previews,
      error=error,
      nothing=nothing,
      sign_in=lambda host: gw.policy.host(host).route.sign_in,
    )

  @admin.post("/admin/internet/off")
  @admin.post("/admin/internet/off/preview")
  async def set_internet_off(request: Request, off: int = Form()):
    if _previewing(request):
      return _preview(
        request,
        *([] if off else gw.policy.preview_internet_on()),
        nothing="No host has both its Internet switch on and a grant that covers "
        "the internet, so no one gets in yet.",
      )
    store.set_setting("internet_off", "1" if off else "")
    log.info("internet access off=%s", bool(off))
    return await _pushed(request, "/admin/web-routes", _web_routes_page)

  @admin.get("/admin/web-routes")
  async def admin_web_routes(request: Request):
    return _web_routes_page(request)

  @admin.get("/admin/routes")
  async def admin_routes(request: Request):
    return _routes_page(request)

  def _new_route_page(request, error="", status=200, form=None):
    return _admin_page(
      request,
      "route_new.html",
      status,
      title="Add a route",
      back="/admin/routes",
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

  def _no_sign_in(host) -> str:
    return (
      f"{host} is not on the sign-in domain, {store.sign_in_domain}. A browser "
      "keeps its sign-in for one domain only, so the gateway cannot ask this "
      "host's visitors to sign in."
    )

  def _registered(app, host):
    # A stale form must not act on a new owner of the same hostname.
    found = routes.loaded().get(app)
    return found and host != gw.auth_host and found.routes.get(host)

  async def _switch(request, app, host, where, page, **switch: bool):
    if not _registered(app, host):
      text = "This route has changed. Reload the page."
      return (
        _preview(request, error=text)
        if _previewing(request)
        else page(request, text, 400)
      )
    if _previewing(request):
      return _preview(request, gw.policy.preview_switch(app, host, **switch))
    match switch:
      case {"paused": paused}:
        store.set_paused(app, host, paused)
      case {"internet": internet}:
        store.set_internet(app, host, internet)
    log.info("admin set %s host=%s app=%s", switch, host, app)
    return await _pushed(request, where, page)

  @admin.post("/admin/routes/paused")
  @admin.post("/admin/routes/paused/preview")
  async def set_paused(
    request: Request, app: str = Form(), host: str = Form(""), paused: int = Form()
  ):
    return await _switch(
      request, app, host, "/admin/routes", _routes_page, paused=bool(paused)
    )

  @admin.post("/admin/routes/internet")
  @admin.post("/admin/routes/internet/preview")
  async def set_internet(
    request: Request, app: str = Form(), host: str = Form(""), internet: int = Form()
  ):
    return await _switch(
      request, app, host, "/admin/web-routes", _web_routes_page, internet=bool(internet)
    )

  @admin.post("/admin/routes/forget")
  async def forget_route(request: Request, app: str = Form(), host: str = Form("")):
    if _registered(app, host):
      return _routes_page(
        request, f"{host} is routed again. Its grants are in use.", 400
      )
    store.forget_host(app, host)
    log.info("admin forgot host=%s app=%s", host, app)
    return await _pushed(request, "/admin/routes")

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
      if not apps.host_ok(sub, domain):
        raise ValueError(
          "A name is letters, digits and dashes, such as nas or tv.media."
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
      gw.policy.set_network(
        apps.OWN + sub, host, scope=db.Scope.LAN, grant=db.NetworkGrant.PASS
      )
    return await _pushed(request, "/admin/routes")

  @admin.post("/admin/routes/delete")
  async def delete_route(request: Request, app: str = Form(), host: str = Form("")):
    route = _registered(app, host)
    if not route:
      return _routes_page(request, "This route has changed. Reload Local Routes.", 400)
    if route.made_by in _kelso_makers(store.tokens()):
      return _routes_page(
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
    return await _pushed(request, "/admin/routes")

  def _domain_accounts_page(request, error="", status=200, add=None):
    return _admin_page(
      request,
      "domain_accounts.html",
      status,
      title="Domain accounts",
      here=ACCOUNTS,
      error=error,
      rows=store.domain_accounts(),
      add=add,
    )

  @admin.get(ACCOUNTS)
  async def admin_domain_accounts(request: Request):
    return _domain_accounts_page(request)

  def _domain_account_page(request, aid, error="", status=200, new_password=""):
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
      grants=gw.policy.rows_for(aid),
      targets=_targets(routes.loaded()),
      visitors=[(aid, domain_account["username"])],
      browsers=store.domain_account_sessions(aid),
      new_password=new_password,
    )

  @admin.get(ACCOUNTS + "/{aid}")
  async def admin_domain_account(request: Request, aid: int):
    return _domain_account_page(request, aid, new_password=_shown_once(request))

  def _did(what, aid, *more):
    found = store.domain_account(aid)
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
      aid = await store.add_domain_account(username, name[:100], password)
    except ValueError as e:
      form = {"username": username, "name": name}
      return _domain_accounts_page(request, str(e), 400, add=form)
    _did("added", aid)
    return _show_once(request, f"{ACCOUNTS}/{aid}", password)

  @admin.post(ACCOUNTS + "/{aid}/password")
  async def reset_password(request: Request, aid: int):
    if not store.domain_account(aid):
      return _domain_account_page(request, aid)
    password = secrets.token_urlsafe(9)
    await store.set_password(aid, password)
    _did("reset the password of", aid)
    return _show_once(request, f"{ACCOUNTS}/{aid}", password)

  @admin.post(ACCOUNTS + "/{aid}/active")
  async def set_active(aid: int, active: int = Form(), back: str = Form("")):
    store.set_active(aid, bool(active))
    _did("activated" if active else "deactivated", aid)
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
    return _done(ACCOUNTS)

  def _granting_page(back: str):
    """The page a grant was edited on, and how to show it again with a problem."""
    if back == "/admin/web-routes":
      return back, _web_routes_page
    if found := re.fullmatch(f"{ACCOUNTS}/([0-9]+)", back):
      return back, lambda request, error, status: _domain_account_page(
        request, int(found[1]), error, status
      )
    return "/admin/routes", _routes_page

  @admin.post("/admin/grants")
  @admin.post("/admin/grants/preview")
  async def change_grant(
    request: Request,
    visitor: str = Form(),
    target: str = Form(),
    scope: db.Scope = Form(),
    access: Choice = Form(),
    app_account: str = Form(""),
    back: str = Form(""),
  ):
    where, page = _granting_page(back)
    app, _, host = target.partition("/")
    try:
      if visitor != "anyone" and not visitor.isdecimal():
        raise ValueError("Choose Anyone or a domain account.")
      account = None if visitor == "anyone" else int(visitor)
      name = app_account.strip() or None
      change = GrantChange(app, host, account, scope, access, name)
      if _previewing(request):
        return _preview(request, gw.policy.preview_grant(change))
      gw.policy.save(change)
    except ValueError as e:
      if _previewing(request):
        return _preview(request, error=str(e))
      return page(request, str(e), 400)
    log.info(
      "admin set grant=%s scope=%s visitor=%s host=%s app=%s",
      access,
      scope,
      visitor,
      host,
      app,
    )
    if not where.startswith(ACCOUNTS):
      where += f"#grants-{host}"
    return await _pushed(request, where, page)

  def _relay_slots() -> int:
    return ((gw.frontend.status or {}).get("relay") or {}).get("slots") or 1024

  def _settings_page(request, error="", status=200, new_key="", relay_address=None):
    known = gw.known()
    self_signed = bool(known.get("self_signed"))
    saved_relay = store.settings.get("relay_address", "")
    raw_relay_status = known.get("relay")
    relay_status = (
      raw_relay_status
      if saved_relay
      and raw_relay_status
      and raw_relay_status.get("address") == saved_relay
      else None
    )
    names = (relay_status or {}).get("names") or []
    accepted = [n["name"] for n in names if n["relay"] == "accepted"]
    certificates = {c["name"]: c for c in known.get("certificates") or []}
    looked_up = {d["name"]: d for d in known.get("domains") or []}
    routed = collections.Counter(store.domain_of(row["host"]) for row in store.routes())
    domains = []
    for name in sorted(store.domains):
      found = looked_up.get(name, {})
      offered = [n for n in names if store.domain_of(n["name"]) == name]
      domains.append(
        {
          "name": name,
          "certificate": _certificate_summary(
            # Its own two, and any for names further under it.
            {n: certificates.get(n, {}) for n in (name, f"*.{name}")}
            | {
              n: c
              for n, c in certificates.items()
              if store.domain_of(n.removeprefix("*.")) == name
            }
          ),
          "caa": found.get("caa", ""),
          "caa_problem": found.get("caa_problem", ""),
          "caa_record": found.get("caa_record", ""),
          "web_dns": found.get("web_dns"),
          "lan_dns": found.get("lan_dns"),
          "offered": len(offered),
          "carried": sum(n["name"] in accepted for n in offered),
          "routes": routed[name],
        }
      )
    return _admin_page(
      request,
      "settings.html",
      status,
      title="Settings",
      here="/admin/settings",
      error=error or gw.frontend.error,
      settings=store.settings,
      auth_host=gw.auth_host,
      auth_label=cfg.auth_label,
      domains=domains,
      tokens=store.tokens(),
      new_key=new_key,
      scopes=SCOPES,
      # The frontend ends TLS on the admin listener and passes plain HTTP on.
      admin_url=f"https://{request.url.netloc}",
      acme_account=known.get("acme_account", ""),
      direct_internet=bool(store.settings.get("direct_internet")),
      relay_set=bool(saved_relay),
      relay_slots=_relay_slots(),
      relay_address=saved_relay if relay_address is None else relay_address,
      relay_key=store.settings["relay_key"],
      relay_command=_relay_command(store.settings["relay_key"]),
      self_signed=self_signed,
      relay_status=relay_status,
      relay_problems=[
        (n["name"], problem) for n in names if (problem := _relay_problem(n))
      ],
      relay_since=_timestamp((relay_status or {}).get("since")),
      connectors=store.connectors(),
      origin_service=f"https://{_url_host(request.url.hostname)}:443",
      frontend=gw.frontend,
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

  @admin.post("/admin/domains")
  async def add_domain(request: Request, name: str = Form(""), token: str = Form("")):
    name, token = name.strip().lower().rstrip("."), token.strip()
    self_signed = bool((gw.frontend.status or {}).get("self_signed"))
    try:
      if "." not in name or not apps.SUBDOMAIN.fullmatch(name) or len(name) > 240:
        raise ValueError("A domain is a name such as example.com or apps.example.com.")
      if not token and not self_signed:
        raise ValueError(
          "A domain needs a Cloudflare API token that may edit its DNS records: "
          "the gateway proves it holds the domain with one to get its certificate."
        )
      if what := gw.reserved(name):
        raise ValueError(f"{name} is {what}'s name, so it cannot be a domain.")
      # The route would change domain under its app: lose or gain sign-in, and
      # no longer be the route kelso registered.
      if taken := store.routes_taken_by(name):
        raise ValueError(
          f"{', '.join(taken)} {'is' if len(taken) == 1 else 'are'} already "
          f"routed under another domain. Remove {'it' if len(taken) == 1 else 'them'}"
          f" first, then add {'it' if len(taken) == 1 else 'them'} under {name}."
        )
    except ValueError as e:
      return _settings_page(request, str(e), 400)
    store.put_domain(name, token)
    log.info("domain set name=%s", name)
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/domains/delete")
  async def delete_domain(request: Request, name: str = Form()):
    hosts = [
      row["host"] for row in store.routes() if store.domain_of(row["host"]) == name
    ]
    others = len(store.domains) > 1
    try:
      if hosts:
        raise ValueError(
          f"{name} still has routes: {', '.join(hosts)}. Remove them first, on "
          "Local Routes or with `kelso unload` for an app kelso runs."
        )
      if store.settings.get("relay_address") == name:
        raise ValueError(
          f"The relay is found through {name}. Change the relay address first."
        )
      if name == store.sign_in_domain and (others or store.connectors()):
        raise ValueError(
          f"{name} is the sign-in domain. "
          + (
            "Choose another one first."
            if others
            else "Remove the web gateways first: their server names are under it."
          )
        )
    except ValueError as e:
      return _settings_page(request, str(e), 400)
    store.delete_domain(name)
    log.info("domain removed name=%s", name)
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/settings/sign-in-domain")
  async def set_sign_in_domain(request: Request, name: str = Form()):
    # Existing hostnames would stop serving visitors.
    exposed = [
      host
      for app in routes.loaded().values()
      for host in app.routes
      if store.signs_in(host) and store.route_settings(app.id, host).internet
    ]
    try:
      if name not in store.domains:
        raise ValueError("Choose one of this gateway's domains.")
      if name != store.sign_in_domain and exposed:
        raise ValueError(
          f"{', '.join(sorted(exposed))} would lose sign-in while on the "
          "internet: only names under the sign-in domain have it. Turn off "
          "their Internet switch first, on Internet Routes."
        )
      if (host := f"{cfg.auth_label}.{name}") in store.domains:
        raise ValueError(
          f"The sign-in host would be {host}, which is one of this gateway's "
          "domains. Remove that domain first."
        )
      if name != store.sign_in_domain and (app := routes.by_host(host)):
        raise ValueError(
          f"The sign-in host would be {host}, which is routed to {app.name}. "
          "Remove that route first."
        )
    except ValueError as e:
      return _settings_page(request, str(e), 400)
    if name != store.sign_in_domain:
      store.set_sign_in_domain(name)
      log.info("sign-in domain set name=%s", name)
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/settings/direct-internet")
  async def set_direct_internet(request: Request, on: int = Form()):
    store.set_setting("direct_internet", int(bool(on)))
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/settings/relay")
  async def set_relay(request: Request, address: str = Form(""), limit: str = Form("")):
    limit = limit.strip()
    most = _relay_slots()
    try:
      address = _relay_address(address, store.domains)
      if limit and not (limit.isdecimal() and 1 <= int(limit) <= most):
        raise ValueError(
          f"Connections at once is a number from 1 to {most}, or empty for all {most}."
        )
    except ValueError as e:
      return _settings_page(request, str(e), 400, relay_address=address)
    store.set_setting("relay_address", address)
    store.set_setting("relay_limit", limit)
    log.info("relay set address=%s limit=%s", address or "-", limit or "-")
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/settings/relay-key")
  async def new_relay_key(request: Request):
    store.new_relay_key()
    log.info("relay key replaced")
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/web-gateways")
  async def add_web_gateway(request: Request, name: str = Form("")):
    name = name.strip()
    try:
      if not TOKEN_NAME.fullmatch(name):
        raise ValueError(
          "A web gateway's name is up to 40 letters, digits, dots, dashes or _."
        )
      if not store.sign_in_domain:
        raise ValueError(
          "Add a domain first: a web gateway's Origin Server Name is under the "
          "sign-in domain."
        )
      store.add_connector(name)
    except ValueError as e:
      return _settings_page(request, str(e), 400)
    log.info("web gateway added name=%s", name)
    return await _pushed(request, "/admin/settings", _settings_page)

  @admin.post("/admin/web-gateways/delete")
  async def delete_web_gateway(request: Request, name: str = Form()):
    store.delete_connector(name)
    log.info("web gateway removed name=%s", name)
    return await _pushed(request, "/admin/settings", _settings_page)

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
