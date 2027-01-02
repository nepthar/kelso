import errno
import json
import socket
import socketserver
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import api
import pytest


class _UnixHTTPServer(socketserver.UnixStreamServer):
  allow_reuse_address = True


def _unix_server(path, handler):
  srv = _UnixHTTPServer(str(path), handler)
  thread = threading.Thread(target=srv.serve_forever, daemon=True)
  thread.start()
  return srv


def test_api_talks_over_unix_socket_and_handles_errors(monkeypatch):
  with tempfile.TemporaryDirectory(dir="/tmp", prefix="kui-") as base:
    sock_path = Path(base) / "k.sock"

    class Handler(BaseHTTPRequestHandler):
      def log_message(self, *args):
        pass

      def _reply(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

      def do_GET(self):
        if self.path == "/version":
          self._reply(200, json.dumps({"api": 8}).encode())
        elif self.path == "/bad-json":
          self._reply(502, b"not json", "text/plain")
        elif self.path == "/fail":
          self._reply(400, json.dumps({"error": "bad request"}).encode())
        elif self.path == "/icon":
          self._reply(200, b"<svg/>", "image/svg+xml")
        elif self.path == "/not-icon":
          self._reply(200, b"plain", "text/plain")

      def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length))
        self._reply(200, json.dumps({"echo": body}).encode())

    srv = _unix_server(sock_path, Handler)
    monkeypatch.setattr(api, "API", "")
    monkeypatch.setattr(api, "SOCKET", str(sock_path))
    try:
      assert api.where() == str(sock_path)
      assert api.api("/version") == {"api": 8}
      assert api.api("/echo", "POST", {"k": "v"}) == {"echo": {"k": "v"}}
      assert api.image("/icon") == ("image/svg+xml", b"<svg/>")
      assert api.image("/not-icon") is None
      with pytest.raises(api.ApiError, match="not JSON \\(502\\)"):
        api.api("/bad-json")
      with pytest.raises(api.ApiError, match="bad request"):
        api.api("/fail")
    finally:
      srv.shutdown()
      srv.server_close()


def test_api_unix_socket_missing_and_eopnotsupp_hints(monkeypatch):
  with tempfile.TemporaryDirectory(dir="/tmp", prefix="kui-") as base:
    missing = Path(base) / "missing.sock"
    monkeypatch.setattr(api, "API", "")
    monkeypatch.setattr(api, "SOCKET", str(missing))
    with pytest.raises(api.ApiError, match="No socket at"):
      api.api("/version")
    assert api.image("/icon") is None

    def unsupported(self, _addr):
      raise OSError(errno.EOPNOTSUPP, "Operation not supported on socket")

    monkeypatch.setattr(socket.socket, "connect", unsupported)
    with pytest.raises(api.ApiError, match="Docker Desktop"):
      api.api("/version")


def test_api_rejects_malformed_tcp_address(monkeypatch):
  monkeypatch.setattr(api, "API", "host-without-port")
  with pytest.raises(api.ApiError, match="must be host:port"):
    api.connect()
