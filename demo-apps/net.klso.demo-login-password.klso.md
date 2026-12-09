# Login Demo: Password

Signs in with one password and no username, as kelso-gw's own admin page
does. There is one account, `alice`, and its password is `alice-pa55word`.

To sign a visitor in, a gateway would post the password to `/login` and give
the browser the `session` cookie it sets. Posting to `/logout` with that
cookie ends the session.

```toml klso_path="manifest.toml"
[app]
version      = "0.1.0"
display_name = "Login Demo: Password"
description  = "Signs in with one password and no username"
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
import os
import secrets
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

PASSWORD = "alice-pa55word"
sessions = set()

PAGE = """\
<!doctype html>
<title>Login Demo: Password</title>
<h1>Login Demo: Password</h1>
{body}
"""

SIGNED_IN = """\
<p>Welcome, alice</p>
<form method="post" action="/logout"><button>Sign out</button></form>
"""

SIGNED_OUT = """\
<p>{message}</p>
<form method="post" action="/login">
  <input name="password" type="password" placeholder="Password" autofocus>
  <button>Sign in</button>
</form>
"""


class Handler(BaseHTTPRequestHandler):
  def session(self):
    cookie = SimpleCookie(self.headers.get("Cookie", ""))
    return cookie["session"].value if "session" in cookie else None

  def send(self, status, body="", headers=()):
    data = body.encode()
    self.send_response(status)
    self.send_header("Content-Type", "text/html; charset=utf-8")
    self.send_header("Content-Length", str(len(data)))
    for name, value in headers:
      self.send_header(name, value)
    self.end_headers()
    self.wfile.write(data)

  def do_GET(self):
    if self.session() in sessions:
      self.send(200, PAGE.format(body=SIGNED_IN))
    else:
      self.send(200, PAGE.format(body=SIGNED_OUT.format(message="Not signed in")))

  def do_POST(self):
    if self.path == "/login":
      length = int(self.headers.get("Content-Length", 0))
      form = parse_qs(self.rfile.read(length).decode())
      if form.get("password", [""])[0] != PASSWORD:
        body = SIGNED_OUT.format(message="Wrong password")
        self.send(401, PAGE.format(body=body))
        return
      token = secrets.token_urlsafe(24)
      sessions.add(token)
      cookie = f"session={token}; Path=/; HttpOnly; SameSite=Lax"
      self.send(303, headers=[("Location", "/"), ("Set-Cookie", cookie)])
    elif self.path == "/logout":
      sessions.discard(self.session())
      cookie = "session=; Path=/; Max-Age=0"
      self.send(303, headers=[("Location", "/"), ("Set-Cookie", cookie)])
    else:
      self.send(404, "Not found")


port = int(os.environ.get("PORT", "8080"))
ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
```
