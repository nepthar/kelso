import json
import re

import api
import pytest
import server
from fakekelsod import APP_DETAIL, FakeShell
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocketDisconnect

_shell = FakeShell().start()

# Absolute: TestClient opens a relative websocket URL on `testserver`, which
# neither the origin check nor the cookie jar would take for kelso.test.
BASE = "wss://kelso.test"
WS = f"{BASE}/apps/kelso-ui/shell/ws"


@pytest.fixture
def kelsod(monkeypatch):
  monkeypatch.setattr(api, "API", _shell.address)
  _shell.paths.clear()
  return _shell


def drain(ws):
  out = b""
  with pytest.raises(WebSocketDisconnect) as closed:
    while True:
      out += ws.receive_bytes()
  return out, closed.value


def test_relays_both_ways_and_passes_the_close_on(client, kelsod):
  with client.websocket_connect(f"{WS}?unit=main") as ws:
    ws.send_bytes(b"hi")
    assert ws.receive_bytes() == b"hi"
    ws.send_text(json.dumps({"resize": [80, 24]}))
    assert ws.receive_bytes() == b'ctl:{"resize": [80, 24]}'
    ws.send_bytes(b"exit\r")
    _, closed = drain(ws)
  assert (closed.code, closed.reason) == (1000, "exited 0")
  assert kelsod.paths == ["/apps/kelso-ui/shell?unit=main&started_by=kelso_ui"]


def test_passes_a_refusal_on(client, kelsod):
  with client.websocket_connect(f"{BASE}/apps/mealie/shell/ws") as ws:
    out, closed = drain(ws)
  assert closed.code == 4001
  assert b"not running" in out


def _socket_paths(routes):
  for route in routes:
    match route:
      case WebSocketRoute(path=path):
        yield path
    # FastAPI keeps an included router whole, behind a wrapper.
    inner = getattr(route, "original_router", route)
    yield from _socket_paths(getattr(inner, "routes", []))


# Every websocket route, path parameters filled in. The front door middleware
# sees only HTTP, so each socket has to refuse for itself, new ones included.
SOCKETS = [
  BASE + re.sub(r"{[^}]+}", "kelso-ui", path)
  for path in _socket_paths(server.app.routes)
]


def test_every_socket_is_covered():
  assert f"{BASE}/apps/kelso-ui/shell/ws" in SOCKETS
  assert f"{BASE}/host/shell/ws" in SOCKETS


@pytest.mark.parametrize("url", SOCKETS)
def test_every_socket_needs_a_session(anon, kelsod, url):
  with anon.websocket_connect(url) as ws:
    _, closed = drain(ws)
  assert closed.code == 4003
  assert "Session expired" in closed.reason
  assert kelsod.paths == []


@pytest.mark.parametrize("url", SOCKETS)
def test_every_socket_refuses_another_site(client, kelsod, url):
  with client.websocket_connect(
    url, headers={"origin": "https://jellyfin.kelso.test"}
  ) as ws:
    _, closed = drain(ws)
  assert closed.code == 4003
  assert "another site" in closed.reason
  assert kelsod.paths == []


def test_only_the_shell_page_allows_inline_styles(client, fake):
  shell = client.get("/apps/kelso-ui/shell")
  policy = shell.headers["content-security-policy"]
  assert "style-src 'self' 'unsafe-inline'" in policy
  assert "script-src 'self';" in policy
  assert (
    "unsafe-inline"
    not in client.get("/apps/kelso-ui").headers["content-security-policy"]
  )
  assert 'data-src="/apps/kelso-ui/shell/ws?unit=main"' in shell.text


def test_the_shell_page_has_no_unit_picker(client, fake, monkeypatch):
  units = [dict(u, state="running") for u in APP_DETAIL["units"]]
  monkeypatch.setitem(APP_DETAIL, "units", units)
  text = client.get("/apps/kelso-ui/shell?unit=worker").text
  assert "<h1>Shell on Kelso UI / worker</h1>" in text
  assert 'data-src="/apps/kelso-ui/shell/ws?unit=worker"' in text
  assert "?unit=main" not in text
  first = client.get("/apps/kelso-ui/shell").text
  assert 'data-src="/apps/kelso-ui/shell/ws?unit=main"' in first


def test_the_shell_header_has_status_size_reconnect_and_pop_out(client, fake):
  text = client.get("/apps/kelso-ui/shell").text
  bar = text.split('<header class="bar">')[1].split("</header>")[0]
  assert '<a class="back" href="/apps/kelso-ui"' in bar
  assert '<img class="app-icon" src="/icons/kelso-ui"' in bar
  assert '<span id="terminal-status"><span class="status">' in bar
  assert 'id="terminal-size"' in bar
  toolbar = text.split('<div class="toolbar" role="toolbar">')[1].split("</div>")[0]
  assert 'class="ribbon" id="terminal-reconnect">' in toolbar
  assert "<span>Reconnect</span>" in toolbar
  assert (
    'class="ribbon" id="terminal-pop" data-pop="/apps/kelso-ui/shell?unit=main&amp;pop=1"'
    in toolbar
  )
  assert 'id="terminal-away" hidden' in text and "Bring it back" in text


def test_the_shell_offers_the_units_commands_to_paste(client, fake, monkeypatch):
  text = client.get("/apps/kelso-ui/shell").text
  assert " / main · kelso</title>" in text and "<title>Shell on " in text
  toolbar = text.split('<div class="toolbar" role="toolbar">')[1].split("</div>")[0]
  assert 'id="terminal-commands"' in toolbar
  assert 'data-cmd="true"' in text
  assert 'data-cmd="run-tests &lt;i data-evil=&#34;1&#34;&gt;' in text

  units = [dict(u, state="running") for u in APP_DETAIL["units"]]
  monkeypatch.setitem(APP_DETAIL, "units", units)
  worker = client.get("/apps/kelso-ui/shell?unit=worker").text
  assert "terminal-commands" not in worker and "shell-commands" not in worker


def test_nothing_running_draws_no_terminal(client, fake):
  text = client.get("/apps/mealie/shell").text
  assert "Start it to open a shell" in text
  assert 'id="shell"' not in text
  assert "xterm.js" not in text


def test_the_host_shell_is_relayed_too(client, kelsod):
  with client.websocket_connect(f"{BASE}/host/shell/ws") as ws:
    ws.send_bytes(b"hi")
    assert ws.receive_bytes() == b"hi"
  assert kelsod.paths == ["/host/shell?started_by=kelso_ui"]


def test_the_sidebar_offers_the_host_shell(client, fake):
  assert '<a class="side-row" href="/host/shell"' in client.get("/volumes").text
  page = client.get("/host/shell")
  shell = page.text
  assert "<h1>Shell on tycho " in shell
  assert 'class="back"' not in shell
  assert 'data-pop="/host/shell?pop=1"' in shell
  assert "unsafe-inline" in page.headers["content-security-policy"]


@pytest.mark.parametrize("path", ["/host/shell", "/apps/kelso-ui/shell"])
def test_a_shell_pops_out_of_the_frame(client, fake, path):
  framed, bare = client.get(path).text, client.get(f"{path}?pop=1").text
  assert '<nav class="side"' in framed and '<header class="bar">' in framed
  assert '<main class="solo">' in bare
  for chrome in ('class="side"', 'class="bar"', "<dialog", "stripes"):
    assert chrome not in bare, chrome
  assert 'id="terminal"' in bare and "js/terminal.js" in bare
  assert "xterm.css" in bare
  assert "Reconnect" not in bare and "terminal-pop" not in bare
  assert "shell-commands" not in bare
  assert "<title>Shell on " in bare


def test_only_a_page_that_offers_it_pops_out(client, fake):
  assert '<nav class="side"' in client.get("/volumes?pop=1").text
