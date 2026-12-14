# Login Demo: Header

Has no sign-in page of its own: it believes the `Remote-User` header on every
request, as apps behind an authenticating proxy (Authelia, Authentik) do. Any
name in the header is an account, made the first time it is seen; `alice`,
`bob` and `family` are there from the start. It has no passwords.

Its own host port is reachable directly, so it believes the header only with
`X-Demo-Proxy-Secret` set to `proxy_secret`; without both it shows "Not
signed in". A gateway signs a visitor in by sending both headers on every
request, which is what `[sign_in.main]` says. Its Sign out button has no session
to end: it reloads the page, and the next request is signed in again unless
the gateway has stopped sending the header.

`/api/whoami` answers with the account as JSON, `{"account": null}` when no
one is signed in. It is in `open_paths`, so a gateway lets it through without
a sign-in, the way a phone app's API calls would go: signed out it says
`null` rather than sending you to sign in, and signed in it names you.

```toml klso_path="manifest.toml"
[app]
version      = "0.1.0"
display_name = "Login Demo: Header"
description  = "Believes a Remote-User header sent with a shared secret"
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

[sign_in.main]
level       = "header"
user_header = "Remote-User"
headers     = { X-Demo-Proxy-Secret = "${proxy_secret}" }
open_paths  = ["/api/"]
```

```python klso_path="server.py"
import hmac
import html
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROXY_SECRET = os.environ.get("PROXY_SECRET", "").encode()
users = ["alice", "bob", "family"]

PAGE = """\
<!doctype html>
<title>Login Demo: Header</title>
<h1>Login Demo: Header</h1>
<p>{status}</p>
{logout}
<h2>Accounts seen</h2>
<ul>
{users}
</ul>
"""


LOGOUT = '<form method="post" action="/logout"><button>Sign out</button></form>'


class Handler(BaseHTTPRequestHandler):
  def user(self):
    name = self.headers.get("Remote-User", "")
    given = self.headers.get("X-Demo-Proxy-Secret", "")
    if not name or not PROXY_SECRET:
      return None
    return name if hmac.compare_digest(given.encode(), PROXY_SECRET) else None

  def do_GET(self):
    name = self.user()
    if self.path == "/api/whoami":
      self.send(json.dumps({"account": name}).encode(), "application/json")
      return
    if name and name not in users:
      users.append(name)
    status = f"Welcome, {html.escape(name)}" if name else "Not signed in"
    items = "\n".join(f"<li>{html.escape(user)}</li>" for user in users)
    logout = LOGOUT if name else ""
    data = PAGE.format(status=status, logout=logout, users=items).encode()
    self.send(data, "text/html; charset=utf-8")

  def send(self, data, content_type):
    self.send_response(200)
    self.send_header("Content-Type", content_type)
    self.send_header("Content-Length", str(len(data)))
    self.end_headers()
    self.wfile.write(data)

  def do_POST(self):
    self.send_response(303 if self.path == "/logout" else 404)
    self.send_header("Location", "/")
    self.send_header("Content-Length", "0")
    self.end_headers()


port = int(os.environ.get("PORT", "8080"))
ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
```
