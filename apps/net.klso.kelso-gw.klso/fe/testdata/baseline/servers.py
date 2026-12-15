import base64, hashlib, json, re, socket, ssl, sys, threading, time

REC = "/rec"


def read_head(conn):
  data = b""
  while b"\r\n\r\n" not in data:
    chunk = conn.recv(65536)
    if not chunk:
      return None, b""
    data += chunk
  head, rest = data.split(b"\r\n\r\n", 1)
  return head, rest


def read_exact(conn, rest, n):
  while len(rest) < n:
    chunk = conn.recv(65536)
    if not chunk:
      break
    rest += chunk
  return rest[:n], rest[n:]


def read_chunked(conn, rest):
  raw = rest
  while not (raw.endswith(b"\r\n\r\n") and re.search(rb"(^|\r\n)0\r\n", raw)):
    chunk = conn.recv(65536)
    if not chunk:
      break
    raw += chunk
  return raw


def parse(conn):
  head, rest = read_head(conn)
  if head is None:
    return None
  lines = head.decode("latin-1").split("\r\n")
  headers = []
  for line in lines[1:]:
    name, _, value = line.partition(":")
    headers.append([name, value.strip()])
  low = {n.lower(): v for n, v in headers}
  body = b""
  if "chunked" in low.get("transfer-encoding", "").lower():
    body = read_chunked(conn, rest)
  elif "content-length" in low:
    body, _ = read_exact(conn, rest, int(low["content-length"]))
  return {"request_line": lines[0], "headers": headers, "body": body, "low": low}


def record(server, req, peer):
  out = {
    "server": server,
    "peer": peer,
    "request_line": req["request_line"],
    "headers": req["headers"],
    "body_length": len(req["body"]),
    "body": req["body"][:600].decode("latin-1"),
  }
  with open(f"{REC}/{server}.jsonl", "a") as f:
    f.write(json.dumps(out) + "\n")
  return out


def send(conn, status, headers=(), body=b""):
  head = f"HTTP/1.1 {status}\r\n" + "".join(f"{n}: {v}\r\n" for n, v in headers)
  conn.sendall(head.encode("latin-1") + b"\r\n" + body)


def echo(conn, req, server, peer):
  rec = record(server, req, peer)
  path = req["request_line"].split(" ")[1]
  low = req["low"]
  if low.get("upgrade", "").lower() == "websocket":
    accept = base64.b64encode(hashlib.sha1((low.get("sec-websocket-key", "") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    send(conn, "101 Switching Protocols", [("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Accept", accept)])
    conn.settimeout(5)
    try:
      while data := conn.recv(65536):
        conn.sendall(data)
    except OSError:
      pass
    return
  if "/sse" in path or "/slow" in path:
    ctype = "text/event-stream" if "/sse" in path else "application/octet-stream"
    send(conn, "200 OK", [("Content-Type", ctype), ("Transfer-Encoding", "chunked")])
    for i in range(3):
      piece = f"data: event {i}\n\n".encode() if "/sse" in path else f"piece {i}\n".encode()
      conn.sendall(b"%x\r\n%s\r\n" % (len(piece), piece))
      time.sleep(1)
    conn.sendall(b"0\r\n\r\n")
    return
  if "/trailers" in path:
    send(conn, "200 OK", [("Content-Type", "application/grpc"), ("Transfer-Encoding", "chunked"), ("Trailer", "Grpc-Status, Grpc-Message")])
    conn.sendall(b"5\r\nhello\r\n0\r\nGrpc-Status: 0\r\nGrpc-Message: ok\r\n\r\n")
    return
  if "/hang" in path:
    time.sleep(240)
    return
  body = json.dumps(rec).encode()
  send(conn, "200 OK", [("Content-Type", "application/json"), ("Content-Length", len(body)), ("Connection", "close")], body)


def forward_auth(conn, req, peer):
  record("auth", req, peer)
  uri = req["low"].get("x-forwarded-uri", "")
  m = re.search(r"/fa/([a-z0-9-]+)", uri)
  mode = m.group(1) if m else "ok-nocookie"
  extra = [("X-Not-Listed", "from-auth"), ("Set-Cookie", "fa_ok=1; Path=/")]
  if mode == "ok-nocookie":
    send(conn, "200 OK", [("Content-Length", 0)])
  elif mode == "ok-emptycookie":
    send(conn, "200 OK", [("Cookie", ""), ("Content-Length", 0)])
  elif mode == "ok-identity":
    send(conn, "200 OK", [("Cookie", "app_session=from-auth"), ("Remote-User", "visitor@example.com"), ("Remote-Email", "visitor@example.com"), *extra, ("Content-Length", 0)])
  elif mode == "302":
    body = b"go sign in"
    send(conn, "302 Found", [("Location", "https://home.example.com/sign-in?app=gated"), ("Set-Cookie", "a=1; Path=/; Secure"), ("Set-Cookie", "b=2; Path=/; Secure"), ("Cookie", "app_session=from-auth"), ("Remote-User", "visitor@example.com"), ("X-Not-Listed", "from-auth"), ("Content-Type", "text/plain"), ("Content-Length", len(body))], body)
  elif mode == "401":
    body = b"not signed in"
    send(conn, "401 Unauthorized", [("Www-Authenticate", 'Basic realm="x"'), ("Set-Cookie", "c=3; Path=/"), ("X-Not-Listed", "from-auth"), ("Content-Type", "text/plain"), ("Content-Length", len(body))], body)
  elif mode == "429":
    send(conn, "429 Too Many Requests", [("Retry-After", "7"), ("Content-Length", 0)])
  elif mode == "503":
    body = b"busy"
    send(conn, "503 Service Unavailable", [("Retry-After", "1"), ("Content-Length", len(body))], body)
  elif mode == "hang":
    time.sleep(240)
  elif mode == "big":
    body = b"x" * 70000
    send(conn, "200 OK", [("Remote-User", "visitor@example.com"), ("Content-Length", len(body))], body)
  elif mode == "big-denied":
    body = b"x" * 70000
    send(conn, "401 Unauthorized", [("Content-Length", len(body))], body)


def handle(conn, peer, server):
  try:
    conn.settimeout(300)
    req = parse(conn)
    if req is None:
      return
    if server == "main" and req["request_line"].split(" ")[1].startswith("/forward-auth"):
      forward_auth(conn, req, peer)
    else:
      echo(conn, req, server, peer)
  except OSError:
    pass
  finally:
    try:
      conn.close()
    except OSError:
      pass


def serve(port, server, tls=None):
  s = socket.create_server(("0.0.0.0", port), reuse_port=True)
  while True:
    conn, addr = s.accept()
    if tls:
      try:
        conn = tls.wrap_socket(conn, server_side=True)
      except (OSError, ssl.SSLError):
        conn.close()
        continue
    threading.Thread(target=handle, args=(conn, addr[0], server), daemon=True).start()


if sys.argv[1] == "echo":
  ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
  ctx.load_cert_chain("/srv/upstream.crt", "/srv/upstream.key")
  threading.Thread(target=serve, args=(9443, "echo-tls", ctx), daemon=True).start()
  serve(9000, "echo")
else:
  threading.Thread(target=serve, args=(8001, "admin"), daemon=True).start()
  serve(8000, "main")
