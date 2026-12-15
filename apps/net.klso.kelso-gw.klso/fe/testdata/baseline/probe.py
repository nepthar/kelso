import json, os, re, socket, ssl, subprocess, sys, threading, time

BASE = os.path.expanduser("~/traefik-baseline")
PORTS = {"web": 18000, "websecure": 14430, "admin": 18443}
COOKIE = "__Host-kelso_gw_host=tok; app_session=orig"
SPOOF = [
  ("X-Forwarded-For", "203.0.113.9"), ("X-Forwarded-Host", "evil.example.net"),
  ("X-Forwarded-Proto", "http"), ("X-Forwarded-Port", "1"),
  ("X-Forwarded-Server", "spoof"), ("X-Forwarded-Uri", "/spoof"),
  ("X-Forwarded-Method", "DELETE"), ("X-Forwarded-Prefix", "/spoof"),
  ("X-Real-Ip", "203.0.113.9"), ("Forwarded", "for=203.0.113.9;proto=http"),
  ("CF-Connecting-IP", "203.0.113.9"), ("X-Kelso-Gw-Public", "0"),
  ("X-Kelso-Gw-Admin", "guess"), ("Remote-User", "mallory@example.com"),
  ("Remote-Email", "mallory@example.com"),
]


def build(method, path, host, headers=(), body=b"", version="HTTP/1.1", close=True):
  lines = [f"{method} {path} {version}"]
  if host is not None:
    lines.append(f"Host: {host}")
  lines += [f"{n}: {v}" for n, v in headers]
  if close and not any(n.lower() == "connection" for n, _ in headers):
    lines.append("Connection: close")
  if body and not any(n.lower() in ("content-length", "transfer-encoding") for n, _ in headers):
    lines.append(f"Content-Length: {len(body)}")
  return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def connect(entry, sni, alpn=None):
  s = socket.create_connection(("127.0.0.1", PORTS[entry]), timeout=15)
  if entry == "web" or sni is False:
    return s, None
  ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
  ctx.check_hostname = False
  ctx.verify_mode = ssl.CERT_NONE
  if alpn:
    ctx.set_alpn_protocols(alpn)
  t = ctx.wrap_socket(s, server_hostname=sni)
  der = t.getpeercert(binary_form=True)
  pem = ssl.DER_cert_to_PEM_cert(der)
  subject = subprocess.run(["openssl", "x509", "-noout", "-subject"], input=pem, capture_output=True, text=True).stdout.strip()
  return t, {"cert_subject": subject, "alpn": t.selected_alpn_protocol(), "version": t.version()}


def read_all(s, limit=None, stamps=None, start=None):
  data = b""
  s.settimeout(limit or 15)
  try:
    while True:
      chunk = s.recv(65536)
      if not chunk:
        break
      if stamps is not None:
        stamps.append([round((time.monotonic() - start) * 2) / 2, chunk.decode("latin-1")])
      data += chunk
  except (socket.timeout, TimeoutError):
    data += b"<<client stopped waiting>>"
  except (ConnectionResetError, ssl.SSLError) as e:
    data += f"<<{type(e).__name__}>>".encode()
  return data


def parse_response(data):
  if b"\r\n\r\n" not in data:
    return {"raw": data.decode("latin-1")}
  head, body = data.split(b"\r\n\r\n", 1)
  lines = head.decode("latin-1").split("\r\n")
  headers = [[n, v.strip()] for n, _, v in (l.partition(":") for l in lines[1:])]
  out = {"status_line": lines[0], "headers": headers}
  low = {n.lower(): v for n, v in headers}
  text = body.decode("latin-1")
  if "chunked" in low.get("transfer-encoding", "").lower():
    out["body_raw_chunked"] = text[:800]
  elif text.startswith('{"server"'):
    out["body"] = "<the upstream's record, below>"
    for h in headers:
      if h[0].lower() == "content-length":
        h[1] = "<n>"
  elif len(text) > 400:
    out["body"] = text[:80] + f"... ({len(body)} bytes)"
  else:
    out["body"] = text
  return out


def sizes():
  files = {n: f"{BASE}/rec/{n}.jsonl" for n in ("echo", "echo-tls", "auth", "main", "admin")}
  files["access_log"] = f"{BASE}/log/access.log"
  return {k: (p, os.path.getsize(p) if os.path.exists(p) else 0) for k, p in files.items()}


def new_lines(before):
  time.sleep(0.4)
  out = {}
  for k, (p, n) in before.items():
    if os.path.exists(p):
      with open(p, "rb") as f:
        f.seek(n)
        got = [json.loads(l) for l in f.read().decode().splitlines() if l.strip()]
      if got:
        if k == "access_log":
          for g in got:
            g.pop("level", None); g.pop("msg", None)
        out[k] = got
  return out


CASES = []


def case(name, about, entry="websecure", sni="", raw=b"", **kw):
  CASES.append(dict(name=name, about=about, entry=entry, sni=sni, raw=raw, **kw))


def run_raw(c):
  before = sizes()
  sni = c["sni"]
  if sni == "":
    m = re.search(rb"\r\nHost: ([^\r:]*)", c["raw"])
    sni = m.group(1).decode().rstrip(".") if m else None
  request = {"entrypoint": c["entry"], "raw": c["raw"].decode("latin-1")}
  if c["entry"] != "web":
    request["sni"] = sni if sni else None
  try:
    s, tls = connect(c["entry"], sni, c.get("alpn"))
  except Exception as e:
    return {"request": request, "error": f"{type(e).__name__}: {e}", **new_lines(before)}
  start = time.monotonic()
  if c.get("ws"):
    s.sendall(c["raw"])
    resp = b""
    s.settimeout(10)
    while b"\r\n\r\n" not in resp:
      chunk = s.recv(4096)
      if not chunk:
        break
      resp += chunk
    frame = bytes([0x81, 0x85, 1, 2, 3, 4]) + bytes(b ^ k for b, k in zip(b"hello", b"\x01\x02\x03\x04\x01"))
    echoed = None
    if resp.startswith(b"HTTP/1.1 101"):
      s.sendall(frame)
      try:
        echoed = s.recv(4096) == frame
      except OSError:
        echoed = False
    s.close()
    result = {"response": parse_response(resp), "frame_echoed_through": echoed}
  elif c.get("alpn"):
    s.close()
    result = {}
  elif c.get("chunks"):
    s.sendall(c["raw"])
    for piece in c["chunks"]:
      time.sleep(0.3)
      s.sendall(piece)
    result = {"response": parse_response(read_all(s))}
  else:
    s.sendall(c["raw"])
    stamps = [] if c.get("stream") else None
    data = read_all(s, c.get("limit"), stamps, start)
    result = {"response": parse_response(data)}
    if stamps is not None:
      result["arrivals_seconds"] = [t for t, _ in stamps]
  if tls:
    result["tls"] = tls
  return {"request": request, **result, **new_lines(before)}


def run_curl(c):
  before = sizes()
  args = ["curl", "-sk", "--max-time", "15", "-o", "/dev/null", "-v", *c["curl"]]
  p = subprocess.run(args, capture_output=True, text=True)
  lines = [l for l in p.stderr.splitlines() if l.startswith(("< ", "> ")) and l.strip() not in ("<", ">")]
  return {"request": {"curl": " ".join(c["curl"])}, "exchange": lines, **new_lines(before)}


# --- cases ---------------------------------------------------------------

case("open-plain", "An app with no gateway sign-in: what the app receives.",
     raw=build("GET", "/hello?x=1", "open.example.com", [("Cookie", COOKIE)]))
case("auth-host", "The sign-in host goes to main.", raw=build("GET", "/sign-in", "home.example.com", [("Cookie", COOKIE)]))
case("admin-entrypoint", "The admin entry point on its own port, any Host.", entry="admin", sni=None,
     raw=build("GET", "/", "203.0.113.50:8443"))
case("admin-entrypoint-plain-http", "Plain HTTP to the admin entry point.", entry="admin", sni=False,
     raw=build("GET", "/", "203.0.113.50:8443"))
case("websecure-plain-http", "Plain HTTP to the HTTPS entry point.", sni=False,
     raw=build("GET", "/", "open.example.com"))

variants = {
  "plain": SPOOF,
  "underscores": [(n.replace("-", "_"), v) for n, v in SPOOF],
  "mixed-case": [("".join(ch.upper() if i % 2 else ch.lower() for i, ch in enumerate(n)), v) for n, v in SPOOF],
  "duplicates": [x for n, v in SPOOF for x in ((n, v), (n, "198.51.100.7"))],
  "named-in-connection": SPOOF + [("Connection", "close, " + ", ".join(n for n, _ in SPOOF) + ", Cookie")],
}
for vname, hs in variants.items():
  case(f"spoof-{vname}-open", f"Spoofed forwarding, marker and identity headers ({vname}) to an app without sign-in.",
       raw=build("GET", "/spoof", "open.example.com", [*hs, ("Cookie", COOKIE)]))
  case(f"spoof-{vname}-gated", f"The same ({vname}) to a gated app whose auth answers 200 with no headers.",
       raw=build("GET", "/fa/ok-nocookie/spoof", "gated.example.com", [*hs, ("Cookie", COOKIE)]))
  case(f"spoof-{vname}-gated-identity", f"The same ({vname}) to a gated app whose auth answers 200 with Cookie and identity headers.",
       raw=build("GET", "/fa/ok-identity/spoof", "gated.example.com", [*hs, ("Cookie", COOKIE)]))
  case(f"spoof-{vname}-lanonly", f"The same ({vname}) to an app that asks auth only for the LAN check (authResponseHeaders empty).",
       raw=build("GET", "/fa/ok-nocookie/spoof", "lanonly.example.com", [*hs, ("Cookie", COOKIE)]))
case("spoof-admin", "Spoofed admin key and marker at the admin entry point.", entry="admin", sni=None,
     raw=build("GET", "/", "admin.example.com", SPOOF))
case("spoof-admin-underscores", "Underscore spellings at the admin entry point.", entry="admin", sni=None,
     raw=build("GET", "/", "admin.example.com", [(n.replace("-", "_"), v) for n, v in SPOOF]))

nav = [("Accept", "text/html"), ("Sec-Fetch-Mode", "navigate"), ("User-Agent", "probe/1"), ("Cookie", COOKIE)]
case("auth-call-get", "What the forward-auth call carries for a GET with a query.",
     raw=build("GET", "/fa/ok-nocookie/get?q=1&r=two", "gated.example.com", nav))
case("auth-call-post", "What the forward-auth call carries for a POST with a body.",
     raw=build("POST", "/fa/ok-nocookie/post", "gated.example.com", [("Content-Type", "application/x-www-form-urlencoded"), ("Cookie", COOKIE)], b"a=1&b=2"))
ws_headers = [("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Key", "dGhlIHNhbXBsZSBub25jZQ=="), ("Sec-WebSocket-Version", "13"), ("Origin", "https://gated.example.com"), ("Cookie", COOKIE)]
case("websocket-gated", "A websocket upgrade through forward-auth, then one frame each way.", ws=True,
     raw=build("GET", "/fa/ok-identity/ws", "gated.example.com", ws_headers))
case("websocket-open", "A websocket upgrade to an app without sign-in.", ws=True,
     raw=build("GET", "/ws", "open.example.com", ws_headers))
case("websocket-gated-denied", "A websocket upgrade that auth refuses with 401.", ws=True,
     raw=build("GET", "/fa/401/ws", "gated.example.com", ws_headers))

for mode in ("ok-nocookie", "ok-emptycookie", "ok-identity", "302", "401", "429", "503", "big", "big-denied"):
  case(f"auth-{mode}", f"Auth answers '{mode}': what reaches the app and the visitor, and the original Cookie.",
       raw=build("GET", f"/fa/{mode}/page", "gated.example.com", nav))
for mode in ("ok-identity", "302"):
  case(f"auth-{mode}-lanonly", f"Auth answers '{mode}' on a route with authResponseHeaders empty.",
       raw=build("GET", f"/fa/{mode}/page", "lanonly.example.com", nav))
case("auth-unresolvable", "main's container is stopped, so its name does not resolve and forward-auth cannot connect.", stop_main=True,
     raw=build("GET", "/fa/ok-nocookie/page", "gated.example.com", nav))

paths = ["/a;b?x=1;y=2", "/a?q=%zz&r=a;b", "/a%zz", "/a%", "//a//b", "/a/../b", "/a/./b", "/a/%2e%2e/b",
         "/a%2fb", "/a%2Fb", "/a%5cb", "/a%00b", "/a%25b", "/a%3bb", "/A%41b", "/a#frag", "*",
         "https://open.example.com/absolute", "/a b"]
for host in ("gated", "open"):
  for p in paths:
    case(f"path-{host}-{p}", f"Request target {p!r} on {host}: what auth and the app see.",
         raw=build("GET", p, f"{host}.example.com"))

for p in ["/.kelso/callback?code=x", "/.kelso", "/.KELSO/x", "/%2ekelso/x", "/.kelso%2fx", "//.kelso/x",
          "/x/../.kelso/x", "/.kelso/../secret", "/.kelso/./x"]:
  case(f"kelso-prefix-{p}", f"{p!r} on a gated app: main without auth, or the app behind auth?",
       raw=build("GET", p, "gated.example.com", [("Cookie", COOKIE)]))

for h in ["nope.example.com", "evil.example.net", "OPEN.EXAMPLE.COM", "open.example.com.", "open.example.com:443",
          "open.example.com:14430", "open.example.com:1", "[::1]", "203.0.113.5"]:
  case(f"host-{h}", f"Host {h!r} at the HTTPS entry point.", raw=build("GET", "/", h))
case("host-missing-http10", "HTTP/1.0 with no Host.", sni="open.example.com", raw=build("GET", "/", None, version="HTTP/1.0"))
case("host-missing-http11", "HTTP/1.1 with no Host.", sni="open.example.com", raw=build("GET", "/", None))
case("host-two", "Two Host headers.", raw=build("GET", "/", "open.example.com", [("Host", "gated.example.com")]))
case("tls-no-sni", "No SNI, Host open.", sni=None, raw=build("GET", "/", "open.example.com"))
case("tls-sni-differs", "SNI gated, Host open.", sni="gated.example.com", raw=build("GET", "/", "open.example.com"))
case("tls-sni-unknown", "SNI unknown.test, Host open.", sni="unknown.test", raw=build("GET", "/", "open.example.com"))
case("tls-alpn", "ALPN offers h2 and http/1.1 (then speaks HTTP/1.1 if h2 was picked, so only the TLS facts matter).",
     alpn=["h2", "http/1.1"], raw=b"")

for h in ["gated.example.com", "GATED.EXAMPLE.COM", "gated.example.com:18000", "gated.example.com:80", "gated.example.com.",
          "example.com", "a.b.example.com", "evil.example.net", "gated.example.com.evil.example.net",
          "evil.example.net/.example.com", "home.example.com"]:
  case(f"redirect-{h}", f"HTTP to HTTPS redirect for Host {h!r}.", entry="web", raw=build("GET", "/p/q?r=1", h))
case("redirect-post", "HTTP to HTTPS redirect for a POST.", entry="web", raw=build("POST", "/form", "gated.example.com", body=b"a=1"))
case("redirect-no-host", "HTTP/1.0 with no Host on port 80.", entry="web", raw=build("GET", "/", None, version="HTTP/1.0"))
case("redirect-odd-path", "Redirect keeps an odd path?", entry="web", raw=build("GET", "//evil.example.net/%2e%2e", "gated.example.com"))

case("upstream-refused", "The app's upstream refuses the connection.", raw=build("GET", "/", "down.example.com"))
case("upstream-bad-cert", "An https upstream with a self-signed certificate (gw-any-cert).", raw=build("GET", "/", "tlsapp.example.com"))
case("paused-get", "A paused app's host goes to main.", raw=build("GET", "/x?y=1", "paused.example.com", [("Cookie", COOKIE)]))
case("paused-post", "A paused app's host for a POST.", raw=build("POST", "/x", "paused.example.com", body=b"a=1"))

case("sse", "A text/event-stream response, three events a second apart.", stream=True,
     raw=build("GET", "/sse", "open.example.com"))
case("slow-stream", "An octet-stream response, three chunks a second apart.", stream=True,
     raw=build("GET", "/slow", "open.example.com"))
case("sse-gated", "Server-sent events behind forward-auth.", stream=True,
     raw=build("GET", "/fa/ok-identity/sse", "gated.example.com", [("Cookie", COOKIE)]))
up = [("Transfer-Encoding", "chunked"), ("Content-Type", "text/plain")]
case("chunked-upload-open", "A chunked upload, two chunks sent apart.", raw=build("POST", "/upload", "open.example.com", up),
     chunks=[b"5\r\nhello\r\n", b"6\r\n world\r\n0\r\n\r\n"])
case("chunked-upload-gated", "A chunked upload through forward-auth.", raw=build("POST", "/fa/ok-nocookie/upload", "gated.example.com", up),
     chunks=[b"5\r\nhello\r\n", b"6\r\n world\r\n0\r\n\r\n"])
case("chunked-upload-trailer", "A chunked upload with a request trailer.", raw=build("POST", "/upload", "open.example.com", up + [("Trailer", "X-Sum")]),
     chunks=[b"5\r\nhello\r\n0\r\nX-Sum: 1\r\n\r\n"])
case("trailers-http11", "An upstream's response trailers, over HTTP/1.1.", raw=build("GET", "/trailers", "open.example.com"))

R = "--resolve open.example.com:14430:127.0.0.1 --resolve gated.example.com:14430:127.0.0.1".split()
case("h2-get", "HTTP/2 GET: what the app receives.", curl=[*R, "--http2", "https://open.example.com:14430/h2"])
case("h2-grpc-like", "HTTP/2 POST like gRPC, with response trailers.", curl=[*R, "--http2", "-X", "POST", "-H", "Content-Type: application/grpc", "-H", "TE: trailers", "--data-binary", "hello", "https://open.example.com:14430/trailers"])
case("h2-gated", "HTTP/2 through forward-auth.", curl=[*R, "--http2", "-H", "Cookie: " + COOKIE, "https://gated.example.com:14430/fa/ok-identity/h2"])
case("h2-spoof", "HTTP/2 with spoofed headers.", curl=[*R, "--http2", *sum((["-H", f"{n}: {v}"] for n, v in SPOOF), []), "https://open.example.com:14430/h2-spoof"])
case("h2-sni-differs", "HTTP/2 with an authority different from SNI (connection reuse).", curl=["--resolve", "gated.example.com:14430:127.0.0.1", "--http2", "-H", "Host: open.example.com", "https://gated.example.com:14430/h2-sni"])


def timeouts():
  out = {}

  def partial():
    s, _ = connect("websecure", "open.example.com")
    t = time.monotonic()
    s.sendall(b"GET / HTTP/1.1\r\nHost: open.example.com\r\n")
    data = read_all(s, 200)
    out["read-timeout-partial-headers"] = {"about": "Send half the headers and wait.", "closed_after_seconds": round(time.monotonic() - t), "response": parse_response(data) if data else "connection closed, nothing sent"}

  def idle():
    s, _ = connect("websecure", "open.example.com")
    s.sendall(build("GET", "/", "open.example.com", close=False))
    s.settimeout(5)
    s.recv(65536)
    t = time.monotonic()
    data = read_all(s, 230)
    out["idle-timeout-keepalive"] = {"about": "Keep a connection open after one response.", "closed_after_seconds": round(time.monotonic() - t), "more_bytes": data.decode("latin-1")}

  def hang(name, host, path):
    before = sizes()
    s, _ = connect("websecure", host)
    t = time.monotonic()
    s.sendall(build("GET", path, host))
    data = read_all(s, 200)
    seen = {}
    for k, recs in new_lines(before).items():
      mine = [r for r in recs if path in json.dumps(r)]
      if mine:
        seen[k] = mine
    out[name] = {"about": f"{host}{path} never answers.", "after_seconds": round(time.monotonic() - t), "response": parse_response(data), **seen}

  threads = [threading.Thread(target=f, args=a) for f, a in [(partial, ()), (idle, ()), (hang, ("upstream-hangs", "open.example.com", "/hang")), (hang, ("auth-hangs", "gated.example.com", "/fa/hang/page"))]]
  for th in threads:
    th.start()
  for th in threads:
    th.join()
  return out


results = []
only = sys.argv[1] if len(sys.argv) > 1 else None
for c in CASES:
  if only and only not in c["name"]:
    continue
  if c.get("stop_main"):
    subprocess.run(["docker", "compose", "-f", f"{BASE}/compose.yml", "kill", "main"], capture_output=True)
  r = run_curl(c) if "curl" in c else run_raw(c)
  if c.get("stop_main"):
    subprocess.run(["docker", "compose", "-f", f"{BASE}/compose.yml", "start", "main"], capture_output=True)
    time.sleep(2)
  results.append({"name": c["name"], "about": c["about"], **r})
  print(c["name"], file=sys.stderr)
def addresses():
  def inspect(fmt, *what):
    return subprocess.run(["docker", "inspect", "-f", fmt, *what], capture_output=True, text=True, check=True).stdout.strip()

  ip = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
  out = {inspect(ip, f"traefik-baseline-{n}-1"): f"<{n}>" for n in ("proxy", "main", "echo")}
  out[inspect("{{(index .IPAM.Config 0).Gateway}}", "traefik-baseline_default")] = "<client>"
  out[inspect("{{.Config.Hostname}}", "traefik-baseline-proxy-1")] = "<proxy-hostname>"
  return out


out = {"cases": results, "addresses": addresses()}
if os.environ.get("TIMEOUTS"):
  out["timeouts"] = timeouts()
json.dump(out, sys.stdout, indent=1)
