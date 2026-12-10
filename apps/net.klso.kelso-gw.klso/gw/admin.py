"""The admin FastAPI app (:8001): HTML management pages, access-log tailer, and /api."""

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import NamedTuple

import api
import db
import throttle
import web
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import apps

log = logging.getLogger("kelso.gw")
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
SUBDOMAIN = re.compile(
  r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*"
)
ADDRESS = re.compile(r"[A-Za-z0-9.:-]+")
TOKEN_NAME = re.compile(r"[A-Za-z0-9._-]{1,40}")
ACCOUNTS = "/admin/domain-accounts"
ACCESS_LOG_BYTES = 32 * 1024 * 1024
ACCESS_LOG_KEEP = 3
ACCESS_LOG_TAIL = 64 * 1024


class RouteRow(NamedTuple):
  host: str
  app: apps.App
  access: db.Access
  upstream: str


class RouteGroup(NamedTuple):
  title: str
  note: str
  empty: str
  # (app, its access, how many passcodes and grants let visitors in)
  apps: list[tuple[apps.App, db.Access, int]]


def _done(to: str) -> RedirectResponse:
  return RedirectResponse(to, status_code=303)


def _check_app_account(app: apps.App, account: str | None) -> None:
  """Raises ValueError unless the gateway can sign a visitor in to the app as this account."""
  if account and not app.signs_in_as_account:
    raise ValueError(
      f"{app.name} cannot sign anyone in as an account, only pass through."
    )
  if account and app.accounts and account not in app.accounts:
    raise ValueError(f"{app.name} has no account named {account}.")


def _check_passcode(value: str) -> None:
  if len(value) < 6 or not value.isprintable():
    raise ValueError("A passcode needs at least 6 printable characters.")


def _requests(access_log: Path, after: int | None):
  """Requests Traefik logged past byte `after` of its access log, and where to read next."""
  try:
    with access_log.open("rb") as f:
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


def rotate_access_log(
  access_log: Path, *, max_bytes: int = ACCESS_LOG_BYTES, keep: int = ACCESS_LOG_KEEP
) -> bool:
  """Copy-truncates `access_log` past `max_bytes`, keeping `keep` rotated copies.

  Traefik holds an open fd in another container, so copy-then-truncate keeps
  it appending to the live path without needing a signal across containers.
  """
  tmp = access_log.with_name(f".{access_log.name}.1.tmp")
  try:
    if access_log.stat().st_size <= max_bytes:
      return False
    if keep > 0:
      shutil.copyfile(access_log, tmp)
      for i in range(keep, 1, -1):
        older = access_log.with_name(f"{access_log.name}.{i - 1}")
        if older.exists():
          os.replace(older, access_log.with_name(f"{access_log.name}.{i}"))
      os.replace(tmp, access_log.with_name(f"{access_log.name}.1"))
    os.truncate(access_log, 0)
    return True
  except OSError:
    tmp.unlink(missing_ok=True)
    return False


async def trim_access_log(access_log: Path) -> None:
  """Rotates Traefik's access log off the event loop whenever it exceeds its limit."""
  while True:
    await asyncio.to_thread(rotate_access_log, access_log)
    await asyncio.sleep(60)


def build_admin(gw) -> FastAPI:
  """Builds the admin FastAPI app bound to `gw`, including `/api/routes`."""
  app_web = gw.web
  store = gw.store
  routes = gw.routes
  kelsod = gw.kelsod
  cfg = gw.config
  # A just-made secret, by admin session and the page that shows it, once.
  shown_once: dict[tuple[str, str], str] = {}

  admin = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
  admin.mount("/static", StaticFiles(directory=web.HERE / "static"), name="static")
  admin.get("/stripes.css")(app_web.stripes_response)
  admin.include_router(api.build_api_router(gw))

  @admin.middleware("http")
  async def admin_guard(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
      auth = request.headers.get("authorization", "")
      who = store.token_name(auth[7:]) if auth.startswith("Bearer ") else None
      if not who:
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
      request.state.made_by = who
      return await call_next(request)
    if path.startswith("/static/") or path == "/stripes.css":
      return await call_next(request)
    if request.method == "POST":
      # Always https to the browser: Traefik ends TLS in front of this listener.
      if not app_web.same_origin(request, f"https://{request.headers.get('host')}"):
        return app_web.message(request, "This form was sent from another site.", 403)
    # The Status page asks for new requests by itself, which is not the admin using it.
    polling = path == "/admin/status/requests"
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
      domain=cfg.domain,
      here=context.pop("here", request.url.path),
      **context,
    )

  def _show_once(request, where: str, secret: str) -> RedirectResponse:
    """Sends the admin to `where`, which shows this secret the one time."""
    shown_once[(request.cookies.get(app_web.admin_cookie, ""), where)] = secret
    return _done(where)

  def _shown_once(request) -> str:
    key = (request.cookies.get(app_web.admin_cookie, ""), request.url.path)
    return shown_once.pop(key, "")

  # -- Admin sign-in / sign-out -----------------------------------------------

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
      # kelso will not start the app with admin_password unset; empty never matches.
      return bool(cfg.admin_password) and hmac.compare_digest(
        password.encode(), cfg.admin_password.encode()
      )

    wait, right = await gw.throttle.check(throttle.ADMIN, matches)
    if wait:
      log.info("admin sign-in refused address=%s", address)
      gw.metrics.attempt("admin", "refused", address)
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

  # -- Status -----------------------------------------------------------------

  def _certificates(loaded_apps):
    """Each certificate the gateway serves: its names and who issues it."""
    nested = sorted(
      {
        f"*.{parent}"
        for app in loaded_apps.values()
        for host in app.hosts
        if (parent := host.split(".", 1)[1]) != cfg.domain
      }
    )
    return [
      ([cfg.domain, f"*.{cfg.domain}"], cfg.issuer),
      *(([name], cfg.issuer) for name in nested),
      (["this admin page"], "Traefik, self-signed"),
    ]

  def _route_rows(loaded_apps, access):
    rows = [
      RouteRow(host, app, access.get(app.id, db.Access()), upstream)
      for app in loaded_apps.values()
      for host, upstream in app.routes
    ]
    return sorted(rows, key=lambda r: r.host)

  def _status_page(request, history, error="", status=200):
    loaded_apps = routes.loaded()
    now = time.time()
    return _admin_page(
      request,
      "status.html",
      status,
      title="Status",
      here="/admin/status",
      error=error,
      routes=_route_rows(loaded_apps, store.all_access()),
      auth_host=cfg.auth_host,
      certificates=_certificates(loaded_apps),
      sessions=store.visitor_sessions(),
      windows=gw.metrics.windows(now),
      live_sessions=store.live_visitor_session_count(),
      top_addresses=store.top_addresses(int(now - 86400) // 3600 * 3600),
      failed_sign_ins=store.failed_sign_ins(now - 86400),
      history=history,
    )

  @admin.get("/admin/status")
  async def admin_status(request: Request):
    return _status_page(request, await asyncio.to_thread(gw.metrics.history))

  @admin.get("/admin/status/requests")
  async def admin_requests(after: int | None = Query(None, ge=0)):
    rows, at = _requests(cfg.access_log, after)
    return {"rows": rows, "next": at}

  @admin.post("/admin/sessions/{sid}/end")
  async def end_session(sid: int):
    store.end_visitor_session(sid)
    return _done("/admin/status")

  # -- Routes & access --------------------------------------------------------

  def _route_groups(loaded_apps, access, counts) -> list[RouteGroup]:
    """The routed apps by who made their routes: kelso, each token, then this page."""
    by_maker: dict[str, list] = {}
    for app in sorted(loaded_apps.values(), key=lambda a: a.name):
      row = (app, access.get(app.id, db.Access()), counts.get(app.id, 0))
      by_maker.setdefault(app.makers, []).append(row)
    groups = []
    addresses = {token["name"]: token["address"] for token in store.tokens()}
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
        "Routes to other hosts, added on this page",
        "None yet. Add route makes one.",
        by_maker.get("admin", []),
      )
    )
    return groups

  def _routes_page(request, error="", status=200):
    loaded_apps = routes.loaded()
    access = store.all_access()
    passcodes, grants = store.passcode_counts(), store.grant_counts()
    counts = {
      app: passcodes.get(app, 0) + grants.get(app, 0) for app in passcodes | grants
    }
    return _admin_page(
      request,
      "routes.html",
      status,
      title="Routes",
      here="/admin/routes",
      error=error,
      groups=_route_groups(loaded_apps, access, counts),
      routed=len(loaded_apps),
      left=sorted((set(access) | set(counts)) - set(loaded_apps)),
      auth_host=cfg.auth_host,
    )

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
    )

  @admin.get("/admin/routes/new")
  async def admin_new_route(request: Request):
    return _new_route_page(request)

  @admin.post("/admin/routes/auth")
  async def set_auth(request: Request, app: str = Form(), on: int = Form()):
    if app not in routes.loaded():
      return _routes_page(request, f"{app} is not routed through this gateway.", 400)
    store.set_auth(app, bool(on))
    gw.write_traefik()
    return _done("/admin/routes")

  @admin.post("/admin/routes/paused")
  async def set_paused(request: Request, app: str = Form(), paused: int = Form()):
    if app not in routes.loaded():
      return _routes_page(request, f"{app} is not routed through this gateway.", 400)
    store.set_paused(app, bool(paused))
    gw.write_traefik()
    return _done("/admin/routes")

  @admin.post("/admin/apps/delete")
  async def forget_app(app: str = Form()):
    if app not in routes.loaded():
      store.forget_app(app)
      gw.write_traefik()
    return _done("/admin/routes")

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
        raise ValueError(
          "A name is letters, digits and dashes, such as nas or tv.media."
        )
      if sub == cfg.auth_label:
        raise ValueError(f"{sub}.{cfg.domain} is the sign-in host.")
      if existing := store.route(sub):
        raise ValueError(f"{sub}.{cfg.domain} already goes to {existing['app']}.")
      if not ADDRESS.fullmatch(address):
        raise ValueError(
          "An address is a host name or an IP address, such as 10.0.0.20."
        )
      if not 0 < port < 65536:
        raise ValueError("A port is a number from 1 to 65535.")
      if scheme not in ("http", "https"):
        raise ValueError("A scheme is http or https.")
    except ValueError as e:
      form = {
        "subdomain": subdomain,
        "address": address,
        "port": port,
        "scheme": scheme,
      }
      return _new_route_page(request, str(e), 400, form)
    store.put_route(
      sub, apps.OWN + sub, cfg.domain, address, port, scheme, None, "admin"
    )
    gw.write_traefik()
    return _done("/admin/routes")

  @admin.post("/admin/routes/delete")
  async def delete_routes(app: str = Form()):
    """Removes every route an app has here. One added on this page goes entirely."""
    for row in store.app_routes(app):
      store.delete_route(row["subdomain"])
    if app.startswith(apps.OWN):
      store.forget_app(app)
    kelsod.clear_cache(app)
    gw.write_traefik()
    return _done("/admin/routes")

  # -- Domain accounts & grants -----------------------------------------------

  def _domain_accounts_page(request, error="", status=200, add=None):
    return _admin_page(
      request,
      "domain_accounts.html",
      status,
      title="Accounts",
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
    loaded_apps = routes.loaded()
    access = store.all_access()
    grants = store.grants_of(aid)
    have = {g["app"] for g in grants}
    return _admin_page(
      request,
      "domain_account.html",
      status,
      title=domain_account["username"],
      here=ACCOUNTS,
      back=ACCOUNTS,
      error=error,
      domain_account=domain_account,
      # (the grant, its app if still routed, that app's access)
      grants=[(g, loaded_apps.get(g["app"]), access.get(g["app"])) for g in grants],
      ungranted=sorted(
        (a for a in loaded_apps.values() if a.id not in have), key=lambda a: a.name
      ),
      browsers=store.domain_account_sessions(aid),
      new_password=new_password,
    )

  @admin.get(ACCOUNTS + "/{aid}")
  async def admin_domain_account(request: Request, aid: int):
    return _domain_account_page(request, aid, new_password=_shown_once(request))

  def _did(what, aid, *more):
    """One log line for something the admin did to a domain account."""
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
    """Gives a domain account a made-up password, shown once, and ends its sessions."""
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

  @admin.post("/admin/grants")
  async def add_grant(
    request: Request,
    domain_account: int = Form(),
    app: str = Form(""),
    account: str = Form(""),
  ):
    found = routes.loaded().get(app)
    account = account.strip() or None
    try:
      if not store.domain_account(domain_account):
        raise ValueError("That domain account no longer exists.")
      if not found:
        raise ValueError(f"{app} is not routed through this gateway.")
      _check_app_account(found, account)
    except ValueError as e:
      return _domain_account_page(request, domain_account, str(e), 400)
    store.put_grant(domain_account, app, account)
    _did("granted", domain_account, f"app={app}", f"account={account or '-'}")
    return _done(f"{ACCOUNTS}/{domain_account}")

  @admin.post("/admin/grants/delete")
  async def delete_grant(domain_account: int = Form(), app: str = Form()):
    store.delete_grant(domain_account, app)
    _did("took a grant from", domain_account, f"app={app}")
    return _done(f"{ACCOUNTS}/{domain_account}")

  # -- Passcodes --------------------------------------------------------------

  def _passcodes_page(request, error="", status=200, add=None):
    loaded_apps = routes.loaded()
    access = store.all_access()
    counts = store.passcode_sign_in_counts()
    passcodes = store.passcodes()
    rows = [
      (
        row,
        loaded_apps.get(row["app"]),
        access.get(row["app"]),
        counts.get(row["id"], 0),
      )
      for row in passcodes
    ]
    rows.sort(key=lambda r: (r[1].name if r[1] else r[0]["app"], r[0]["name"]))
    return _admin_page(
      request,
      "passcodes.html",
      status,
      title="Passcodes",
      here="/admin/passcodes",
      error=error,
      rows=rows,
      apps=sorted(loaded_apps.values(), key=lambda a: a.name),
      per_app=store.passcode_counts(),
      rate=store.settings["passcode_attempts_per_minute"],
      add=add,
    )

  @admin.get("/admin/passcodes")
  async def admin_passcodes(request: Request, add: str | None = None):
    return _passcodes_page(request, add=None if add is None else {"app": add})

  @admin.post("/admin/passcodes")
  async def add_passcode(
    request: Request,
    app: str = Form(),
    name: str = Form(""),
    passcode: str = Form(""),
    account: str = Form(""),
  ):
    found = routes.loaded().get(app)
    account = account.strip() or None
    try:
      if not found:
        raise ValueError(f"{app} is not routed through this gateway.")
      if not name.strip():
        raise ValueError("A passcode needs a name.")
      _check_passcode(passcode)
      _check_app_account(found, account)
      await store.add_passcode(app, name.strip(), passcode, account)
    except ValueError as e:
      form = {"app": app, "name": name, "account": account or ""}
      return _passcodes_page(request, str(e), 400, add=form)
    return _done("/admin/passcodes")

  @admin.post("/admin/passcodes/{pid}/change")
  async def change_passcode(request: Request, pid: int, passcode: str = Form("")):
    try:
      _check_passcode(passcode)
      await store.change_passcode(pid, passcode)
    except ValueError as e:
      return _passcodes_page(request, str(e), 400)
    return _done("/admin/passcodes")

  @admin.post("/admin/passcodes/{pid}/delete")
  async def delete_passcode(pid: int):
    store.delete_passcode(pid)
    return _done("/admin/passcodes")

  @admin.post("/admin/passcodes/{pid}/end")
  async def end_passcode_sign_ins(pid: int):
    store.end_passcode_sign_ins(pid)
    return _done("/admin/passcodes")

  # -- Settings & tokens ------------------------------------------------------

  def _settings_page(request, error="", status=200, new_key=""):
    return _admin_page(
      request,
      "settings.html",
      status,
      title="Settings",
      here="/admin/settings",
      error=error,
      settings=store.settings,
      auth_host=cfg.auth_host,
      tokens=store.tokens(),
      new_key=new_key,
    )

  @admin.get("/admin/settings")
  async def admin_settings(request: Request):
    return _settings_page(request, new_key=_shown_once(request))

  @admin.post("/admin/tokens")
  async def add_token(request: Request, name: str = Form(""), address: str = Form("")):
    name, address = name.strip(), address.strip()
    try:
      if not TOKEN_NAME.fullmatch(name):
        raise ValueError(
          "A token's name is up to 40 letters, digits, dots, dashes or _."
        )
      if address:
        await kelsod.host_apps(address)
      key = store.add_token(name, address)
    except (ValueError, RuntimeError) as e:
      return _settings_page(request, str(e), 400)
    log.info("token added name=%s address=%s", name, address)
    return _show_once(request, "/admin/settings", key)

  @admin.post("/admin/tokens/{tid}/delete")
  async def delete_token(tid: str):
    store.delete_token(tid)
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
      store.set_setting(name, value)
    return _done("/admin/settings")

  return admin
