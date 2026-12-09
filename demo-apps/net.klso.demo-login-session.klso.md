# Login Demo: Session

One account, `alice` with password `alice-pa55word`, and a page whose script
posts the name and password as JSON to `/api/login`. A right one sets a
`session` cookie; `/api/status` answers 200 with it and 401 without. AdGuard
Home signs in this way.

To sign a visitor in, a gateway would post
`{"name": "alice", "password": "alice-pa55word"}` to `/api/login` and give the
browser the `session` cookie from the answer. `/api/logout` ends the session.

```toml klso_path="manifest.toml"
[app]
version      = "0.1.0"
display_name = "Login Demo: Session"
description  = "Signs in with a name and password posted as JSON, then a session cookie"
network_mode = "open"

[volumes]
server = { kind = "app", src = "server.py" }

[run.main]
image       = "python:3.13-alpine"
cmd         = ["python", "/demo/server.py"]
volumes     = { server = "/demo/server.py" }
healthcheck = "wget -q -O /dev/null http://127.0.0.1:8080/ || exit 1"

[run.main.routes]
main = { port = "8080" }
```

```python klso_path="server.py"
import json
import os
import secrets
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USERS = {"alice": "alice-pa55word"}
sessions = {}

PAGE = """\
<!doctype html>
<title>Login Demo: Session</title>
<h1>Login Demo: Session</h1>
<p id="message">Loading</p>
<form id="login" hidden>
  <input name="name" placeholder="Username" autofocus>
  <input name="password" type="password" placeholder="Password">
  <button>Sign in</button>
</form>
<form id="logout" action="/api/logout" hidden><button>Sign out</button></form>
<script>
const message = document.getElementById("message");
const login = document.getElementById("login");

login.onsubmit = async (event) => {
  event.preventDefault();
  const form = new FormData(login);
  const res = await fetch("/api/login", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({name: form.get("name"), password: form.get("password")}),
  });
  if (res.ok) location.reload();
  else message.textContent = "Wrong username or password";
};

fetch("/api/status").then(async (res) => {
  if (res.ok) {
    message.textContent = "Welcome, " + (await res.json()).name;
    document.getElementById("logout").hidden = false;
  } else {
    message.textContent = "Not signed in";
    login.hidden = false;
  }
});
</script>
"""


class Handler(BaseHTTPRequestHandler):
  def session(self):
    cookie = SimpleCookie(self.headers.get("Cookie", ""))
    return cookie["session"].value if "session" in cookie else None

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
    path = self.path.split("?")[0]
    if path == "/api/status":
      user = sessions.get(self.session())
      if user:
        self.send(200, json.dumps({"name": user}))
      else:
        self.send(401, json.dumps({"error": "not signed in"}))
    elif path == "/api/logout":
      sessions.pop(self.session(), None)
      expired = "session=; Path=/; Max-Age=0"
      self.send(302, headers=[("Location", "/"), ("Set-Cookie", expired)])
    else:
      self.send(200, PAGE, "text/html; charset=utf-8")

  def do_POST(self):
    if self.path != "/api/login":
      self.send(404, json.dumps({"error": "not found"}))
      return
    length = int(self.headers.get("Content-Length", 0))
    try:
      body = json.loads(self.rfile.read(length))
      name, password = body["name"], body["password"]
    except (ValueError, KeyError, TypeError):
      self.send(400, json.dumps({"error": "expected name and password"}))
      return
    if USERS.get(name) != password:
      self.send(403, json.dumps({"error": "invalid username or password"}))
      return
    token = secrets.token_hex(16)
    sessions[token] = name
    cookie = f"session={token}; Path=/; HttpOnly; SameSite=Lax"
    self.send(200, "{}", headers=[("Set-Cookie", cookie)])


port = int(os.environ.get("PORT", "8080"))
ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
```
