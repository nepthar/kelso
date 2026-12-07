# /// script
# requires-python = ">=3.13"
# dependencies = ["fastapi", "uvicorn", "python-multipart"]
# ///
"""PROTOTYPE, throwaway: a stub gateway service for ticket 14.

Ticket 13's stub, plus the handoff level: start_session runs on the visitor's
first request to the app, the bundle's handoff page is served at
/.kelso/handoff and fetches the session once from /.kelso/handoff/session,
and end_session runs at sign-out or when a mapping changes. Commands run
through Docker's exec API, standing in for kelsod's
POST /sign-in/{app}/cmd/{name}. All state is in memory.
"""

import base64
import glob
import html
import http.client
import json
import os
import secrets
import shlex
import socket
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
app_sessions: dict[tuple[str, str], dict] = {}  # (sid, app) -> {"out", "handed_off"}
log_lines: list[str] = []
timings: list[float] = []


def log(msg: str) -> None:
    line = time.strftime("%H:%M:%S ") + msg
    log_lines.append(line)
    print(line, flush=True)


class DockerConn(http.client.HTTPConnection):
    def __init__(self) -> None:
        super().__init__("localhost", timeout=30)  # kelsod kills a command at 30 s

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect("/var/run/docker.sock")


def docker(method: str, path: str, body: dict | None = None) -> bytes:
    c = DockerConn()
    c.request(method, path, json.dumps(body) if body is not None else None,
              {"Content-Type": "application/json"})
    return c.getresponse().read()


def run_command(app_name: str, name: str, args: list[str], stdin: str | None = None):
    """Stands in for kelsod's POST /sign-in/{app}/cmd/{name}: the command's
    string in the unit's shell, arguments added to the end."""
    m = APPS[app_name]
    line = m["sign_in"]["commands"][name]["cmd"] + "".join(" " + shlex.quote(a) for a in args)
    if stdin is not None:
        line = f"printf %s {shlex.quote(stdin)} | {line}"
    t0 = time.perf_counter()
    eid = json.loads(docker("POST", f"/containers/{m['proto']['container']}/exec", {
        "Cmd": ["sh", "-c", line], "AttachStdout": True, "AttachStderr": True}))["Id"]
    raw = docker("POST", f"/exec/{eid}/start", {"Detach": False, "Tty": False})
    out, err, i = b"", b"", 0
    while i + 8 <= len(raw):  # Docker's multiplexed stream: 8-byte frame headers
        n = int.from_bytes(raw[i + 4:i + 8], "big")
        if raw[i] == 1:
            out += raw[i + 8:i + 8 + n]
        else:
            err += raw[i + 8:i + 8 + n]
        i += 8 + n
    code = json.loads(docker("GET", f"/exec/{eid}/json"))["ExitCode"]
    ms = round((time.perf_counter() - t0) * 1000)
    log(f"cmd {app_name} {name} exit={code} {ms} ms" + (f" stderr={err.decode().strip()!r}" if err.strip() else ""))
    return code, out.decode()


def start_session(app_name: str, account: str) -> dict | None:
    code, out = run_command(app_name, "start_session", [account])
    if code != 0:
        return None
    try:
        d = json.loads(out)
    except ValueError:
        log(f"start_session {app_name}: output is not JSON")
        return None
    extra = set(d) - {"headers", "cookies", "handoff"}
    if extra:  # unknown keys are refused, as in the manifest
        log(f"start_session {app_name}: unknown keys {sorted(extra)}")
        return None
    d["raw"] = out  # end_session gets exactly these bytes back
    return d


def end_session(sid: str, app_name: str) -> None:
    s = app_sessions.pop((sid, app_name), None)
    if s and "end_session" in APPS[app_name]["sign_in"].get("commands", {}):
        code, _ = run_command(app_name, "end_session", [], stdin=s["out"]["raw"])
        if code != 0:  # the app session may still be live: say so loudly
            log(f"ERROR end_session {app_name} failed; the app session may still be valid")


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
    level = m["sign_in"]["level"]
    if not pc.get("pass_through") and level in ("session", "handoff"):
        key = (link["sid"], app_name)
        if key not in app_sessions:  # the visitor's first request to the app
            d = start_session(app_name, pc["sign_in_as"])
            if d is None:
                return HTMLResponse(f"<p>Could not sign you in to {html.escape(m['proto']['title'])}.", 502)
            app_sessions[key] = {"out": d, "handed_off": False}
        s = app_sessions[key]
        if level == "handoff" and not s["handed_off"]:
            # Absolute: Traefik resolves a relative Location from ForwardAuth
            # against the gateway's own address, not the app's.
            ret = h.get("x-forwarded-uri", "/")
            base = f"{h.get('x-forwarded-proto', 'http')}://{host}"
            return RedirectResponse(f"{base}/.kelso/handoff?" + urlencode({"return": ret}), status_code=302)
        out |= {k: fill(v) for k, v in m["sign_in"].get("headers", {}).items()}
        out |= s["out"]["headers"]
    elif not pc.get("pass_through"):
        out |= headers_for(m["sign_in"], pc["sign_in_as"])
    timings.append(time.perf_counter() - t0)
    return Response(status_code=200, headers=out)


def linked_session(request: Request) -> tuple[str, str] | None:
    """/.kelso/ paths skip ForwardAuth, so they check the host cookie here."""
    hostname = request.headers.get("host", "").split(":")[0]
    link = host_cookies.get(request.cookies.get(HOST_COOKIE) or "")
    if not link or link["host"] != hostname:
        return None
    return link["sid"], BY_HOST[hostname]


@app.get("/.kelso/handoff")
def handoff_page(request: Request) -> Response:
    key = linked_session(request)
    if not key or key not in app_sessions:
        return HTMLResponse("not signed in here", status_code=403)
    m = APPS[key[1]]
    with open(os.path.join(m["proto"]["bundle"], m["sign_in"]["handoff_page"])) as f:
        return HTMLResponse(f.read(), headers={"Cache-Control": "no-store"})


@app.get("/.kelso/handoff/session")
def handoff_session(request: Request) -> Response:
    key = linked_session(request)
    s = app_sessions.get(key) if key else None
    if not s or s["handed_off"]:  # once only
        return JSONResponse({"error": "no session to hand off"}, status_code=404)
    s["handed_off"] = True
    log(f"handoff {key[1]} fetched")
    return JSONResponse({"handoff": s["out"].get("handoff", {})}, headers={"Cache-Control": "no-store"})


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
    if visitor_sessions[sid]["apps"].get(app) != name:  # a changed mapping ends the app session
        end_session(sid, app)
    visitor_sessions[sid]["apps"][app] = name
    r = send_to_app(sid, app, return_)
    r.set_cookie(GW_COOKIE, sid, httponly=True, samesite="lax", path="/")
    return r


@app.post("/sign-out")
def sign_out(request: Request) -> Response:
    sid = request.cookies.get(GW_COOKIE)
    for a in list(visitor_sessions.get(sid or "", {}).get("apps", {})):
        end_session(sid, a)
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
        "app_sessions": [{"app": a, "handed_off": s["handed_off"],
                          "device": s["out"].get("handoff", {}).get("device_id")}
                         for (_, a), s in app_sessions.items()],
        "forward_auth_handler_ms": {"n": len(ts), "p50": ms(0.5), "p95": ms(0.95)},
        "log": log_lines[-40:],
    })


if __name__ == "__main__":
    write_traefik_config()
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")
