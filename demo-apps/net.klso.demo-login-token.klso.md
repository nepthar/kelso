# Login Demo: Token

Accounts `alice`, `bob` and `family`, each with the password
`<name>-pa55word`. The login page posts a form to `/api/token`, which answers
with an access token and sets it as the `access_token` cookie; `/api/me` names
the signed-in account or answers 401. Mealie signs in this way.

It also takes a reverse proxy's word for who is signing in, on its login page
only: a GET to `/login` carrying `X-Forwarded-User` with an existing account
and `X-Demo-Proxy-Secret` with `proxy_secret` signs that account in and goes
on to `redirect`. It never creates an account from the header. So a gateway
signs a visitor in by sending those two headers and sending the browser to
`/login` first, which is what `[sign_in.<route>]` says.

```toml klso_path="manifest.toml"
[app]
version      = "0.1.0"
display_name = "Login Demo: Token"
description  = "Signs in with a form that sets a token cookie, or a proxy header"
network_mode = "open"

[adv_config]
proxy_secret = { secret = true, default = "auto", desc = "Sent by a gateway with the header that names the account" }

[volumes]
server = { kind = "app", src = "server.py" }

[run.main]
image       = "python:3.13-alpine"
cmd         = ["python", "/demo/server.py"]
volumes     = { server = "/demo/server.py" }
env         = { PROXY_SECRET = "${proxy_secret}" }
healthcheck = "wget -q -O /dev/null http://127.0.0.1:8080/ || exit 1"

[run.main.routes]
main = { port = "8080" }

[commands.accounts]
cmd  = "printf '%s\\n' alice bob family"
desc = "List demo accounts"

[sign_in.main]
kind        = "header"
user_header = "X-Forwarded-User"
headers     = { X-Demo-Proxy-Secret = "${proxy_secret}" }
entry_path  = "/login?redirect=${return_path}"

[sign_in.main.commands]
accounts = "accounts"
```

```python klso_path="server.py"
import hmac
import json
import os
import secrets
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

USERS = {name: f"{name}-pa55word" for name in ("alice", "bob", "family")}
PROXY_SECRET = os.environ.get("PROXY_SECRET", "").encode()
tokens = {}

PAGE = """\
<!doctype html>
<title>Login Demo: Token</title>
<h1>Login Demo: Token</h1>
<p id="message">Loading</p>
<form id="login" hidden>
  <input name="username" placeholder="Username" autofocus>
  <input name="password" type="password" placeholder="Password">
  <button>Sign in</button>
</form>
<button id="logout" hidden>Sign out</button>
<script>
const message = document.getElementById("message");
const login = document.getElementById("login");
const logout = document.getElementById("logout");

login.onsubmit = async (event) => {
  event.preventDefault();
  const body = new URLSearchParams(new FormData(login));
  const res = await fetch("/api/token", {method: "POST", body});
  if (res.ok) location.reload();
  else message.textContent = "Wrong username or password";
};

logout.onclick = async () => {
  await fetch("/api/logout", {method: "POST"});
  location.reload();
};

fetch("/api/me").then(async (res) => {
  if (res.ok) {
    message.textContent = "Welcome, " + (await res.json()).username;
    logout.hidden = false;
  } else {
    message.textContent = "Not signed in";
    login.hidden = false;
  }
});
</script>
"""


def sign_in(name):
  token = secrets.token_urlsafe(24)
  tokens[token] = name
  return token, f"access_token={token}; Path=/; HttpOnly; SameSite=Lax"


class Handler(BaseHTTPRequestHandler):
  def token(self):
    cookie = SimpleCookie(self.headers.get("Cookie", ""))
    return cookie["access_token"].value if "access_token" in cookie else None

  def proxy_user(self):
    name = self.headers.get("X-Forwarded-User", "")
    given = self.headers.get("X-Demo-Proxy-Secret", "")
    if not PROXY_SECRET or not hmac.compare_digest(given.encode(), PROXY_SECRET):
      return None
    return name if name in USERS else None

  def send(self, status, body="", ctype="application/json", headers=()):
    data = body.encode()
    self.send_response(status)
    self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(data)))
    for name, value in headers:
      self.send_header(name, value)
    self.end_headers()
    self.wfile.write(data)

  def do_GET(self):
    url = urlsplit(self.path)
    if url.path == "/api/me":
      name = tokens.get(self.token())
      if name:
        self.send(200, json.dumps({"username": name}))
      else:
        self.send(401, json.dumps({"detail": "Not signed in"}))
      return
    name = self.proxy_user() if url.path == "/login" else None
    if name:
      target = parse_qs(url.query).get("redirect", ["/"])[0]
      if not target.startswith("/") or target.startswith("//"):
        target = "/"
      _, cookie = sign_in(name)
      self.send(302, headers=[("Location", target), ("Set-Cookie", cookie)])
    else:
      self.send(200, PAGE, "text/html; charset=utf-8")

  def do_POST(self):
    if self.path == "/api/token":
      length = int(self.headers.get("Content-Length", 0))
      form = parse_qs(self.rfile.read(length).decode())
      name = form.get("username", [""])[0]
      if name not in USERS or form.get("password", [""])[0] != USERS[name]:
        self.send(401, json.dumps({"detail": "Wrong username or password"}))
        return
      token, cookie = sign_in(name)
      body = json.dumps({"access_token": token, "token_type": "bearer"})
      self.send(200, body, headers=[("Set-Cookie", cookie)])
    elif self.path == "/api/logout":
      tokens.pop(self.token(), None)
      expired = "access_token=; Path=/; Max-Age=0"
      self.send(200, "{}", headers=[("Set-Cookie", expired)])
    else:
      self.send(404, json.dumps({"detail": "Not found"}))


port = int(os.environ.get("PORT", "8080"))
ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
```
