# /// script
# requires-python = ">=3.13"
# dependencies = ["fastapi", "uvicorn", "python-multipart"]
# ///
"""PROTOTYPE, throwaway: a stub gateway service for ticket 13.

Serves Traefik's ForwardAuth endpoint, the sign-in host, and /.kelso/callback
on app hosts. Writes Traefik's dynamic config from its own state at start.
One app per apps/*.toml: [proto] (where it runs, prototype only), the
manifest's [sign_in], and [passcodes] (operator state in the real gateway).
All state is in memory. No error handling beyond what makes it run.
"""

import base64
import glob
import html
import json
import os
import secrets
import time
import tomllib
from urllib.parse import quote, urlencode, urlparse

import uvicorn
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

PORT = 8080  # the visitor-facing port Traefik publishes
AUTH_HOST = "auth.localhost"
GW_COOKIE = "kelso_gw"  # on the sign-in host: the visitor session
HOST_COOKIE = "kelso_gw_host"  # on each app host: linked to the visitor session
LIMIT = 3  # failed attempts a minute, per app

# Config secrets, as kelsod's GET /sign-in/{app}/secrets would give them.
SECRETS = {k[7:].lower(): v for k, v in os.environ.items() if k.startswith("SECRET_")}

APPS: dict[str, dict] = {}
for path in sorted(glob.glob("/app/apps/*.toml")):
    with open(path, "rb") as f:
        m = tomllib.load(f)
    APPS[m["proto"]["app"]] = m
BY_HOST = {m["proto"]["host"]: name for name, m in APPS.items()}

visitor_sessions: dict[str, dict] = {}  # sid -> {"apps": {app: passcode_name}}
host_cookies: dict[str, dict] = {}  # token -> {"sid", "host"}
codes: dict[str, dict] = {}  # one-time code -> {"sid", "host", "return", "exp"}
failures: dict[str, list[float]] = {}  # app -> failure times
log_lines: list[str] = []
timings: list[float] = []


def log(msg: str) -> None:
    line = time.strftime("%H:%M:%S ") + msg
    log_lines.append(line)
    print(line, flush=True)


def fill(value: str) -> str:
    for k, v in SECRETS.items():
        value = value.replace("${" + k + "}", v)
    return value


def added_header_names(sign_in: dict) -> list[str]:
    """Every header this app's level may add. Traefik deletes the visitor's
    own value of each, whether or not the gateway sends one."""
    names = list(sign_in.get("headers", {}).keys())
    if sign_in["level"] == "header":
        names.append(sign_in["user_header"])
    if sign_in["level"] == "credential":
        names.append("Authorization")
    return names


def headers_for(sign_in: dict, account: str) -> dict[str, str]:
    out = {k: fill(v) for k, v in sign_in.get("headers", {}).items()}
    level = sign_in["level"]
    if level == "header":
        out[sign_in["user_header"]] = account
    elif level == "credential":
        acct = sign_in["accounts"][account]
        pair = f"{acct.get('user', '')}:{fill(acct['password'])}"
        out["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    return out


def write_traefik_config() -> None:
    """The gateway is the only writer of Traefik's config, derived from state."""
    gw = "http://gateway:8000"
    routers = {"auth": {"rule": f"Host(`{AUTH_HOST}`)", "service": "gateway"}}
    middlewares = {}
    services = {
        "gateway": {"loadBalancer": {"servers": [{"url": gw}]}},
        "whoami": {"loadBalancer": {"servers": [{"url": "http://whoami:80"}]}},
    }
    for name, m in APPS.items():
        host = m["proto"]["host"]
        routers[f"{name}-kelso"] = {
            "rule": f"Host(`{host}`) && PathPrefix(`/.kelso/`)",
            "priority": 1000,
            "service": "gateway",
        }
        routers[name] = {"rule": f"Host(`{host}`)", "middlewares": [f"{name}-auth"], "service": name}
        # PROTOTYPE ONLY: shows exactly what headers reach the app.
        routers[f"{name}-whoami"] = {
            "rule": f"Host(`{host}`) && PathPrefix(`/__whoami`)",
            "priority": 900,
            "middlewares": [f"{name}-auth"],
            "service": "whoami",
        }
        middlewares[f"{name}-auth"] = {
            "forwardAuth": {
                "address": f"{gw}/forward-auth",
                "authResponseHeaders": [*added_header_names(m["sign_in"]), "Cookie"],
            }
        }
        services[name] = {"loadBalancer": {"servers": [{"url": m["proto"]["upstream"]}]}}
    # PROTOTYPE ONLY: Mealie with no hop, to time the hop.
    routers["direct"] = {"rule": "Host(`direct.localhost`)", "service": "mealie"}
    cfg = {"http": {"routers": routers, "middlewares": middlewares, "services": services}}
    with open("/dyn/gateway.yml", "w") as f:
        json.dump(cfg, f, indent=2)  # JSON is valid YAML.
    log(f"wrote /dyn/gateway.yml for {', '.join(APPS)}")


app = FastAPI()


def cookies_without_ours(raw: str) -> str:
    parts = [p.strip() for p in raw.split(";") if p.strip()]
    return "; ".join(p for p in parts if not p.startswith(HOST_COOKIE + "="))


def sign_in_url(app_name: str, ret: str) -> str:
    return f"http://{AUTH_HOST}:{PORT}/sign-in?" + urlencode({"app": app_name, "return": ret})


@app.get("/forward-auth")
def forward_auth(request: Request) -> Response:
    t0 = time.perf_counter()
    h = request.headers
    host = h.get("x-forwarded-host", "")
    hostname = host.split(":")[0]
    app_name = BY_HOST[hostname]
    m = APPS[app_name]
    link = host_cookies.get(request.cookies.get(HOST_COOKIE) or "")
    sess = visitor_sessions.get(link["sid"]) if link else None

    if not link or link["host"] != hostname or not sess or app_name not in sess["apps"]:
        ret = f"{h.get('x-forwarded-proto', 'http')}://{host}{h.get('x-forwarded-uri', '/')}"
        timings.append(time.perf_counter() - t0)
        return RedirectResponse(sign_in_url(app_name, ret), status_code=302)

    pc = m["passcodes"][sess["apps"][app_name]]
    out = {}
    cookie = cookies_without_ours(h.get("cookie", ""))
    if cookie:
        out["Cookie"] = cookie
    if not pc.get("pass_through"):
        out |= headers_for(m["sign_in"], pc["sign_in_as"])
    timings.append(time.perf_counter() - t0)
    return Response(status_code=200, headers=out)


@app.get("/.kelso/callback")
def callback(request: Request, code: str) -> Response:
    c = codes.pop(code, None)
    hostname = request.headers.get("host", "").split(":")[0]
    if not c or c["exp"] < time.time() or c["host"] != hostname:
        return HTMLResponse("bad or expired code", status_code=400)
    token = secrets.token_urlsafe(24)
    host_cookies[token] = {"sid": c["sid"], "host": hostname}
    r = RedirectResponse(c["return"], status_code=302)
    # A new link to this host starts a clean app session: expire every cookie
    # the browser sent here, except ours. Works over plain HTTP, unlike
    # Clear-Site-Data, and needs no manifest key.
    for name in request.cookies:
        if name != HOST_COOKIE:
            r.delete_cookie(name, path="/")
            log(f"callback expired {hostname} cookie {name}")
    r.set_cookie(HOST_COOKIE, token, httponly=True, samesite="lax", path="/")
    return r


def send_to_app(sid: str, app_name: str, ret: str) -> Response:
    host = APPS[app_name]["proto"]["host"]
    if urlparse(ret).hostname != host:  # return must be this app's route
        return HTMLResponse("bad return", status_code=400)
    code = secrets.token_urlsafe(16)
    codes[code] = {"sid": sid, "host": host, "return": ret, "exp": time.time() + 30}
    return RedirectResponse(f"http://{host}:{PORT}/.kelso/callback?code={quote(code)}", status_code=303)


PAGE = """<!doctype html><meta name=viewport content="width=device-width">
<title>Sign in</title><body style="font-family:system-ui;max-width:28rem;margin:3rem auto">
<h1>Sign in to {title}</h1>{msg}
<form method=post action="/sign-in">
<input type=hidden name=app value="{app}"><input type=hidden name=return value="{ret}">
<label>Passcode <input type=password name=passcode autofocus></label>
<button>Sign in</button></form>
{status}
<p><a href="/state">gateway state</a></p></body>"""


def page(request: Request, app_name: str, ret: str, msg: str = "") -> Response:
    sid = request.cookies.get(GW_COOKIE)
    s = visitor_sessions.get(sid or "")
    if s:
        apps = ", ".join(f"{a} by passcode <b>{n}</b>" for a, n in s["apps"].items())
        status = (f"<p>Signed in: {apps or 'nothing'}.</p>"
                  '<form method=post action="/sign-out"><button>Sign out</button></form>')
    else:
        status = "<p>Not signed in.</p>"
    return HTMLResponse(PAGE.format(
        title=html.escape(APPS[app_name]["proto"]["title"]), app=app_name, ret=html.escape(ret),
        msg=f"<p style=color:#b00>{html.escape(msg)}</p>" if msg else "", status=status))


@app.get("/sign-in")
def sign_in_page(request: Request, app: str, ret: str = "") -> Response:
    ret = request.query_params.get("return", "")
    sid = request.cookies.get(GW_COOKIE)
    s = visitor_sessions.get(sid or "")
    if s and app in s["apps"]:  # already have a mapping: straight back
        return send_to_app(sid, app, ret)
    return page(request, app, ret)


@app.post("/sign-in")
def sign_in(request: Request, app: str = Form(), passcode: str = Form(""),
            return_: str = Form("", alias="return")) -> Response:
    addr = request.headers.get("x-forwarded-for", request.client.host)
    title = APPS[app]["proto"]["title"]
    now = time.time()
    recent = [t for t in failures.get(app, []) if now - t < 60]
    failures[app] = recent
    if len(recent) >= LIMIT:
        wait = int(60 - (now - recent[0])) + 1
        log(f"sign-in refused unchecked app={app} addr={addr} (throttled)")
        return page(request, app, return_, f"Too many wrong attempts for {title}. Try again in {wait} seconds.")
    passcodes = APPS[app]["passcodes"]
    name = next((n for n, p in passcodes.items() if secrets.compare_digest(p["secret"], passcode)), None)
    if not name:
        recent.append(now)
        log(f"sign-in wrong app={app} addr={addr}")
        if len(recent) >= LIMIT:
            log(f"lockout app={app} window=60s count={len(recent)}")
        return page(request, app, return_, "Wrong passcode.")
    log(f"sign-in ok app={app} addr={addr} passcode={name}")
    sid = request.cookies.get(GW_COOKIE)
    if sid not in visitor_sessions:
        sid = secrets.token_urlsafe(24)
        visitor_sessions[sid] = {"apps": {}}
    visitor_sessions[sid]["apps"][app] = name
    r = send_to_app(sid, app, return_)
    r.set_cookie(GW_COOKIE, sid, httponly=True, samesite="lax", path="/")
    return r


@app.post("/sign-out")
def sign_out(request: Request) -> Response:
    sid = request.cookies.get(GW_COOKIE)
    visitor_sessions.pop(sid or "", None)
    for t in [t for t, v in host_cookies.items() if v["sid"] == sid]:
        del host_cookies[t]
    log("sign-out")
    r = HTMLResponse("signed out")
    r.delete_cookie(GW_COOKIE)
    return r


@app.get("/state")
def state() -> Response:
    ts = sorted(timings)

    def ms(q: float) -> float:
        return round(ts[int(q * (len(ts) - 1))] * 1000, 3) if ts else 0.0

    return JSONResponse({
        "visitor_sessions": visitor_sessions,
        "host_cookies": {t[:6] + "…": v for t, v in host_cookies.items()},
        "pending_codes": len(codes),
        "forward_auth_handler_ms": {"n": len(ts), "p50": ms(0.5), "p95": ms(0.95)},
        "log": log_lines[-40:],
    })


if __name__ == "__main__":
    write_traefik_config()
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")
