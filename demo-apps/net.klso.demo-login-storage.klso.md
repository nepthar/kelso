# Login Demo: Storage

Signs in with no cookie at all. Accounts `alice`, `bob` and `family`, each
with the password `<name>-pa55word`. The page's script posts
`{"Username": ..., "Pw": ...}` to `/api/login`, keeps the answer in
`localStorage` under `demo_login_credentials`, and sends its `AccessToken` on
later requests as `Authorization: Bearer <token>`. `/api/me` names the account
for a good token and answers 401 otherwise. A reload stays signed in only
because of `localStorage`. Jellyfin's web client signs in this way.

A gateway signs a visitor in with kind `session`: its `sign-in` command,
`sign_in.py`, posts the account's name and password to `/api/login` and
prints the answer as the `local_storage` key `demo_login_credentials`, which
the gateway writes into the visitor's browser. It remembers each token by the
gateway's `app_session_id` in the container's `/tmp`, so a second `start` logs the
old token out first and an `end` logs it out. A restart forgets every token,
as it does for the page's own sign-ins.

```toml klso_path="manifest.toml"
[app]
version      = "0.1.0"
display_name = "Login Demo: Storage"
description  = "Signs in with a token kept in localStorage, no cookie"
network_mode = "open"

[volumes]
server  = { kind = "app", src = "server.py" }
sign_in = { kind = "app", src = "sign_in.py" }

[run.main]
image       = "python:3.13-alpine"
cmd         = ["python", "/demo/server.py"]
volumes     = { server = "/demo/server.py", sign_in = "/demo/sign_in.py" }
healthcheck = "wget -q -O /dev/null http://127.0.0.1:8080/ || exit 1"

[run.main.routes]
main = { port = "8080" }

[commands.sign-in]
cmd  = "python /demo/sign_in.py"
desc = "Answers a gateway's sign-in request, JSON on stdin"

[commands.accounts]
cmd  = "printf '%s\\n' alice bob family"
desc = "List demo accounts"

[sign_in.main]
kind = "session"

[sign_in.main.commands]
session  = "sign-in"
accounts = "accounts"
```

```python klso_path="sign_in.py"
import json
import sys
import urllib.request
from pathlib import Path

APP = "http://127.0.0.1:8080"
TOKENS = Path("/tmp/sign-in")


def post(path, body=None, token=None):
  request = urllib.request.Request(APP + path, json.dumps(body or {}).encode())
  request.add_header("Content-Type", "application/json")
  if token:
    request.add_header("Authorization", f"Bearer {token}")
  with urllib.request.urlopen(request) as response:
    return response.read()


def log_out(saved):
  if saved.exists():
    post("/api/logout", token=saved.read_text())
    saved.unlink()


asked = json.load(sys.stdin)
TOKENS.mkdir(exist_ok=True)
saved = TOKENS / asked["app_session_id"]
log_out(saved)
result = {}
if asked["do"] == "start":
  name = asked["app_account"]
  answer = post("/api/login", {"Username": name, "Pw": f"{name}-pa55word"})
  saved.write_text(json.loads(answer)["AccessToken"])
  storage = {"demo_login_credentials": answer.decode()}
  result = {"local_storage": storage, "session": True}
print(json.dumps(result))
```

```python klso_path="server.py"
import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USERS = {name: f"{name}-pa55word" for name in ("alice", "bob", "family")}
tokens = {}

PAGE = """\
<!doctype html>
<title>Login Demo: Storage</title>
<h1>Login Demo: Storage</h1>
<p id="message">Loading</p>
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

function auth() {
  const saved = JSON.parse(localStorage.getItem(KEY) || "null");
  return saved && {Authorization: `Bearer ${saved.AccessToken}`};
}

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
  await fetch("/api/logout", {method: "POST", headers: auth()});
  localStorage.removeItem(KEY);
  location.reload();
};

(async () => {
  const headers = auth();
  const res = headers && await fetch("/api/me", {headers});
  if (res && res.ok) {
    message.textContent = "Welcome, " + (await res.json()).Name;
    logout.hidden = false;
  } else {
    localStorage.removeItem(KEY);
    message.textContent = "Not signed in";
    login.hidden = false;
  }
})();
</script>
"""


class Handler(BaseHTTPRequestHandler):
  def token(self):
    scheme, _, token = self.headers.get("Authorization", "").partition(" ")
    return token if scheme == "Bearer" else None

  def send(self, status, body="", ctype="application/json"):
    data = body.encode()
    self.send_response(status)
    self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(data)))
    self.end_headers()
    self.wfile.write(data)

  def do_GET(self):
    if self.path == "/api/me":
      name = tokens.get(self.token())
      if name:
        self.send(200, json.dumps({"Name": name}))
      else:
        self.send(401, json.dumps({"error": "not signed in"}))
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
      if name not in USERS or USERS[name] != password:
        self.send(401, json.dumps({"error": "invalid username or password"}))
        return
      token = secrets.token_hex(16)
      tokens[token] = name
      self.send(200, json.dumps({"AccessToken": token, "User": {"Name": name}}))
    elif self.path == "/api/logout":
      tokens.pop(self.token(), None)
      self.send(204)
    else:
      self.send(404, json.dumps({"error": "not found"}))


port = int(os.environ.get("PORT", "8080"))
ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
```
