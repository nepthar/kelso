# Login Demo: Service

The [storage demo](net.klso.demo-login-storage.klso.md)'s app, answered by a
sign-in service instead of a command: the reference for writing one.
Accounts `alice`, `bob` and `family`, each with the password
`<name>-pa55word`. The page keeps its token in `localStorage` and sends it as
`Authorization: Bearer <token>`. `/api/poster` draws a picture for a good
token, given in that header or as `?api_key=<token>`, the way a TV app fetches
an image with its token in the address.

The `sign-in` unit runs `service.py`, which speaks [the sign-in
protocol](../docs/sign-in.md) on a port of `type = "sign_in"`. kelso
publishes that port where only kelso reaches it, and sends the secret it
generated for the app, `KLSO_SIGN_IN_SECRET` in the unit's environment, on
every request; the service refuses a request without it. It answers:

- `start`: logs in to the app as the account, keeps the token under the
  gateway's `session_id`, and gives it as the `local_storage` key
  `demo_login_credentials`.
- `end`: logs that token out.
- `describe`: `/` and `/favicon.ico` are open, `/api/login` is a login path,
  `/api/logout` signs out. Everything else needs a sign-in.
- `check`: finds a token in `Authorization` or `api_key`, asks the app's
  `/api/me` whose it is, and names a session that the token alone matches, in
  either place, for five minutes.

Every token lives in memory: a restart of `main` signs everyone out.

```toml klso_path="manifest.toml"
[app]
version      = "0.1.0"
display_name = "Login Demo: Service"
description  = "A token kept in localStorage, signed in by a sign-in service"
network_mode = "open"

[volumes]
server  = { kind = "app", src = "server.py" }
service = { kind = "app", src = "service.py" }

[run.main]
image       = "python:3.13-alpine"
cmd         = ["python", "/demo/server.py"]
volumes     = { server = "/demo/server.py" }
healthcheck = "wget -q -O /dev/null http://127.0.0.1:8080/ || exit 1"

[run.main.routes]
main = { port = "8080" }

[run.sign-in]
image   = "python:3.13-alpine"
cmd     = ["python", "/demo/service.py"]
volumes = { service = "/demo/service.py" }

[run.sign-in.ports]
sign-in = { port = "9000", type = "sign_in" }

[sign_in]
level    = "session"
service  = "sign-in"
accounts = ["alice", "bob", "family"]
```

```python klso_path="service.py"
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

APP = "http://main:8080"
SECRET = os.environ["KLSO_SIGN_IN_SECRET"]
sessions = {}

DESCRIBE = {
  "open": ["/", "/favicon\\.ico"],
  "login": ["/api/login"],
  "sign_out": ["/api/logout"],
}


def call(path, body=None, token=None):
  data = None if body is None else json.dumps(body).encode()
  request = urllib.request.Request(APP + path, data)
  request.add_header("Content-Type", "application/json")
  if token:
    request.add_header("Authorization", f"Bearer {token}")
  with urllib.request.urlopen(request, timeout=1) as response:
    return response.read()


def log_out(session_id):
  token = sessions.pop(session_id, None)
  if token:
    call("/api/logout", {}, token)


def start(asked):
  log_out(asked["session_id"])
  name = asked["account"]
  answer = call("/api/login", {"Username": name, "Pw": f"{name}-pa55word"})
  sessions[asked["session_id"]] = json.loads(answer)["AccessToken"]
  return {"local_storage": {"demo_login_credentials": answer.decode()}, "session": True}


def check(asked):
  scheme, _, token = asked["headers"].get("authorization", "").partition(" ")
  if scheme != "Bearer":
    token = parse_qs(asked["query"]).get("api_key", [""])[0]
  if not token:
    return {"refused": "no token"}
  try:
    account = json.loads(call("/api/me", token=token))["Name"]
  except urllib.error.HTTPError:
    return {"refused": "not a token the app knows"}
  return {
    "session": "t-" + hashlib.sha256(token.encode()).hexdigest()[:16],
    "account": account,
    "valid_for": 300,
    "match": [
      {"header": "authorization", "contains": f"Bearer {token}"},
      {"query": "api_key", "equals": token},
    ],
  }


def answer(asked):
  if asked["do"] == "start":
    return start(asked)
  if asked["do"] == "end":
    log_out(asked["session_id"])
    return {}
  if asked["do"] == "describe":
    return DESCRIBE
  if asked["do"] == "check":
    return check(asked)
  raise ValueError(f"no request {asked['do']!r} here")


class Handler(BaseHTTPRequestHandler):
  def send(self, status, result):
    data = json.dumps(result).encode()
    self.send_response(status)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(data)))
    self.end_headers()
    self.wfile.write(data)

  def do_POST(self):
    given = self.headers.get("Authorization", "")
    if not hmac.compare_digest(given.encode(), f"Bearer {SECRET}".encode()):
      self.send(401, {"error": "only kelso may ask"})
      return
    if self.path != "/sign-in":
      self.send(404, {"error": "not found"})
      return
    try:
      asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
      self.send(200, answer(asked))
    except Exception as e:
      self.send(500, {"error": f"{type(e).__name__}: {e}"})


ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
```

```python klso_path="server.py"
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

USERS = {name: f"{name}-pa55word" for name in ("alice", "bob", "family")}
tokens = {}

PAGE = """\
<!doctype html>
<title>Login Demo: Service</title>
<h1>Login Demo: Service</h1>
<p id="message">Loading</p>
<img id="poster" hidden width="120" height="80">
<form id="login" hidden>
  <input name="username" placeholder="Username" autofocus>
  <input name="password" type="password" placeholder="Password">
  <button>Sign in</button>
</form>
<button id="logout" hidden>Sign out</button>
<script>
const KEY = "demo_login_credentials";
const message = document.getElementById("message");
const login = document.getElementById("login");
const logout = document.getElementById("logout");
const saved = JSON.parse(localStorage.getItem(KEY) || "null");
const auth = saved && {Authorization: `Bearer ${saved.AccessToken}`};

login.onsubmit = async (event) => {
  event.preventDefault();
  const form = new FormData(login);
  const res = await fetch("/api/login", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({Username: form.get("username"), Pw: form.get("password")}),
  });
  if (!res.ok) {
    message.textContent = "Wrong username or password";
    return;
  }
  localStorage.setItem(KEY, JSON.stringify(await res.json()));
  location.reload();
};

logout.onclick = async () => {
  await fetch("/api/logout", {method: "POST", headers: auth});
  localStorage.removeItem(KEY);
  location.reload();
};

(async () => {
  const res = auth && await fetch("/api/me", {headers: auth});
  if (res && res.ok) {
    message.textContent = "Welcome, " + (await res.json()).Name;
    const poster = document.getElementById("poster");
    poster.src = "/api/poster?api_key=" + encodeURIComponent(saved.AccessToken);
    poster.hidden = false;
    logout.hidden = false;
  } else {
    localStorage.removeItem(KEY);
    message.textContent = "Not signed in";
    login.hidden = false;
  }
})();
</script>
"""

POSTER = """\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 80">
<rect width="120" height="80" fill="#246"/>
<text x="60" y="45" fill="#fff" text-anchor="middle">{name}</text>
</svg>
"""


class Handler(BaseHTTPRequestHandler):
  def account(self):
    scheme, _, token = self.headers.get("Authorization", "").partition(" ")
    if scheme != "Bearer":
      token = parse_qs(urlsplit(self.path).query).get("api_key", [""])[0]
    return tokens.get(token), token

  def send(self, status, body="", ctype="application/json"):
    data = body.encode()
    self.send_response(status)
    self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(data)))
    self.end_headers()
    self.wfile.write(data)

  def do_GET(self):
    path = urlsplit(self.path).path
    name, _ = self.account()
    if path in ("/api/me", "/api/poster") and not name:
      self.send(401, json.dumps({"error": "not signed in"}))
    elif path == "/api/me":
      self.send(200, json.dumps({"Name": name}))
    elif path == "/api/poster":
      self.send(200, POSTER.format(name=name), "image/svg+xml")
    else:
      self.send(200, PAGE, "text/html; charset=utf-8")

  def do_POST(self):
    if self.path == "/api/login":
      length = int(self.headers.get("Content-Length", 0))
      try:
        body = json.loads(self.rfile.read(length))
        name, password = body["Username"], body["Pw"]
      except (ValueError, KeyError, TypeError):
        self.send(400, json.dumps({"error": "expected Username and Pw"}))
        return
      if USERS.get(name) != password:
        self.send(401, json.dumps({"error": "invalid username or password"}))
        return
      token = secrets.token_hex(16)
      tokens[token] = name
      self.send(200, json.dumps({"AccessToken": token, "User": {"Name": name}}))
    elif self.path == "/api/logout":
      tokens.pop(self.account()[1], None)
      self.send(204)
    else:
      self.send(404, json.dumps({"error": "not found"}))


ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
```
