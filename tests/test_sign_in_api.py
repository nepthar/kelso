import json
import subprocess
from urllib.parse import parse_qs

import pytest
from fastapi.testclient import TestClient

from kelso.daemon.sign_in_api import create_sign_in_app
from kelso.lib import sign_in
from kelso.lib.config import GATEWAY_APP, load_config_file
from kelso.lib.connections import MOUNT_KINDS
from kelso.lib.kelso import KelsoCtx
from tests.test_gateway_provider import (
  GATEWAY,
  RECIPES,
  RECIPES_MANIFEST,
  _bundle,
  _fake_gw,
  _ok,
)


@pytest.fixture
def host(kelso_env, monkeypatch):
  with kelso_env.config.open("a") as f:
    f.write('\n[gateway_provider.home]\nkind = "kelso_gw"\ndomain = "home.example"\n')
  _bundle(kelso_env, GATEWAY_APP, GATEWAY)
  _bundle(kelso_env, RECIPES, RECIPES_MANIFEST)
  _ok(kelso_env, "load", GATEWAY_APP)
  _ok(kelso_env, "load", RECIPES)
  _fake_gw(monkeypatch)
  return kelso_env


def _client(kelso_env) -> TestClient:
  return TestClient(
    create_sign_in_app(lambda: KelsoCtx(load_config_file(kelso_env.config)))
  )


def _start(host, app, **more):
  request = {"do": "start", "app": str(app), "accepts": ["headers"], **more}
  return _client(host).post("/sign-in", json=request)


def test_start_gives_an_accounts_headers_and_entry_path(host):
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  secret = _ok(host, "secret", "reveal", RECIPES, "proxy_secret").strip()

  response = _start(host, RECIPES, account="family", session_id="k3Jx0pQ9vTz1")

  assert response.status_code == 200
  assert response.json() == {
    "headers": {
      "X-Forwarded-User": "family",
      "X-Proxy-Secret": secret,
    },
    "entry_path": "/login?redirect=${return_path}",
  }
  assert _start(host, RECIPES).json() == {}
  ended = {"do": "end", "app": str(RECIPES), "session_id": "k3Jx0pQ9vTz1"}
  assert _client(host).post("/sign-in", json=ended).json() == {}


def test_start_fails_when_the_gateway_cannot_apply_headers(host):
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  request = {"do": "start", "app": str(RECIPES), "account": "family", "accepts": []}

  response = _client(host).post("/sign-in", json=request)

  assert response.status_code == 400
  assert "headers" in response.json()["error"]


def test_an_app_off_the_gateway_is_refused(host):
  response = _start(host, RECIPES, account="family")

  assert response.status_code == 200
  assert "refused" in response.json()


def test_an_account_on_an_app_without_sign_in_is_refused(host):
  _ok(host, "config", GATEWAY_APP, "subdomain=gw")

  assert "refused" in _start(host, GATEWAY_APP, account="admin").json()


def test_an_unknown_app_is_an_error(host):
  assert _start(host, "net.test.nope", account="family").status_code == 400


def test_a_bad_session_id_is_an_error(host):
  response = _start(host, RECIPES, account="family", session_id="a b; c")
  assert response.status_code == 400


def test_apps_lists_the_apps_on_a_sign_in_gateway(host):
  assert _client(host).post("/sign-in", json={"do": "apps"}).json() == {"apps": []}

  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)

  response = _client(host).post("/sign-in", json={"do": "apps"})
  assert response.json() == {"apps": [str(RECIPES)]}


def test_an_unknown_request_is_an_error_that_names_it(host):
  response = _client(host).post("/sign-in", json={"do": "frobnicate"})

  assert response.status_code == 400
  assert "frobnicate" in response.json()["error"]


def _fake_ssh(monkeypatch, returncode=0, stdout="", stderr=""):
  calls = []

  def run(command, **kwargs):
    calls.append((command, kwargs.get("input")))
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)

  monkeypatch.setattr("kelso.lib.sign_in.subprocess.run", run)
  return calls


def test_a_request_naming_a_host_is_sent_on_over_ssh(host, monkeypatch):
  calls = _fake_ssh(monkeypatch, stdout='{"apps": ["net.test.far"]}')

  response = _client(host).post(
    "/sign-in", json={"do": "apps", "host": "harbor.local", "user": "kelso"}
  )

  assert response.json() == {"apps": ["net.test.far"]}
  [(command, sent)] = calls
  assert command[0] == "ssh"
  assert command[-3:-1] == ["--", "kelso@harbor.local"]
  assert command[-1].endswith("kelso sign-in answer")
  assert json.loads(sent) == {"do": "apps"}


@pytest.mark.parametrize(
  "address",
  [
    {"host": "-oProxyCommand=touch /tmp/x"},
    {"host": "harbor.local; reboot"},
    {"host": "harbor.local", "user": "-l root"},
    {"host": "harbor.local", "user": "a@b"},
  ],
)
def test_a_bad_address_never_reaches_ssh(host, monkeypatch, address):
  calls = _fake_ssh(monkeypatch)

  response = _client(host).post("/sign-in", json={"do": "apps", **address})

  assert response.status_code == 400
  assert calls == []


@pytest.mark.parametrize(
  "returncode, stdout, stderr, said",
  [
    (255, "", "kelso@harbor.local: Permission denied (publickey).", "ssh key"),
    (255, "", "ssh: Could not resolve hostname harbor.local", "Could not find"),
    (127, "", "bash: kelso: command not found", "not installed"),
    (2, "", "kelso: error: argument command: invalid choice", "too old"),
    (1, '{"error": "no"}', "", "harbor.local: no"),
    (0, "Welcome to harbor", "", "did not answer as kelso does"),
  ],
)
def test_a_host_that_does_not_answer_says_why(
  host, monkeypatch, returncode, stdout, stderr, said
):
  _fake_ssh(monkeypatch, returncode, stdout, stderr)

  response = _client(host).post(
    "/sign-in", json={"do": "apps", "host": "harbor.local", "user": "kelso"}
  )

  assert response.status_code == 502
  assert said in response.json()["error"]


def test_the_answer_command_answers_a_request_on_stdin(host):
  result = host.run("sign-in", "answer", input='{"do": "apps"}')
  assert result.returncode == 0
  assert json.loads(result.stdout) == {"apps": []}

  refused = host.run("sign-in", "answer", input='{"do": "apps", "host": "x"}')
  assert refused.returncode == 1
  assert "error" in json.loads(refused.stdout)


def test_the_sign_in_api_serves_nothing_of_the_admin_api(host):
  client = _client(host)

  assert client.get("/apps").status_code == 404
  assert client.get("/version").status_code == 404
  assert client.post("/jobs", json={}).status_code == 404


def test_the_sign_in_connection_cannot_see_the_admin_socket(host):
  config = load_config_file(host.config)
  mounted = MOUNT_KINDS["kelso.sign_in"].host_path(config)

  assert config.sign_in_socket_path.parent == mounted
  assert config.admin_socket_path.parent != mounted
  assert mounted not in config.admin_socket_path.parents


STORAGE = "net.test.storage"
STORAGE_MANIFEST = """\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "alpine:latest"
routes = { main = { port = "9001" } }

[commands.sign-in]
cmd = "python /app/sign_in.py"

[sign_in]
level = "session"
command = "sign-in"
accounts = ["alice"]
"""
ACCEPTS = ["headers", "cookies", "local_storage"]


@pytest.fixture
def storage(host):
  _bundle(host, STORAGE, STORAGE_MANIFEST)
  _ok(host, "load", STORAGE)
  _ok(host, "config", STORAGE, "route.main=home")
  _ok(host, "start", STORAGE)
  return host


def _fake_command(monkeypatch, returncode=0, stdout="{}", stderr=""):
  calls = []

  def run(command, **kwargs):
    calls.append((command, json.loads(kwargs["input"])))
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)

  monkeypatch.setattr("kelso.lib.sign_in.subprocess.run", run)
  return calls


def _session(host, **more):
  request = {"do": "start", "app": STORAGE, "session_id": "s1", "accepts": ACCEPTS}
  return _client(host).post("/sign-in", json=request | more)


def test_a_session_level_start_runs_the_command_with_the_request(storage, monkeypatch):
  printed = {"local_storage": {"k": "v"}, "session": True}
  calls = _fake_command(monkeypatch, stdout=json.dumps(printed))

  response = _session(storage, account="alice", origin="https://s.home.example")

  assert response.json() == printed
  [(command, sent)] = calls
  assert command[1:5] == ["compose", "exec", "-T", "main"]
  assert sent == {
    "do": "start",
    "app": STORAGE,
    "account": "alice",
    "session_id": "s1",
    "origin": "https://s.home.example",
    "accepts": ACCEPTS,
  }


def test_a_session_level_end_runs_the_command(storage, monkeypatch):
  calls = _fake_command(monkeypatch)

  ended = {"do": "end", "app": STORAGE, "session_id": "s1"}
  assert _client(storage).post("/sign-in", json=ended).json() == {}
  assert calls[0][1] == ended


def test_a_session_level_start_without_an_account_runs_nothing(storage, monkeypatch):
  calls = _fake_command(monkeypatch)

  assert _session(storage).json() == {}
  assert calls == []


def test_a_session_level_start_checks_the_account(storage, monkeypatch):
  calls = _fake_command(monkeypatch)

  assert "refused" in _session(storage, account="mallory").json()
  assert calls == []


@pytest.mark.parametrize(
  "returncode, stdout, stderr, said",
  [
    (1, "", "Traceback\nKeyError: 'x'", "KeyError: 'x'"),
    (0, "signed in", "", "did not print a JSON object"),
    (0, '{"local_storage": {"k": 1}}', "", "not an object of strings"),
    (0, '{"token": "x"}', "", "cannot hold: token"),
  ],
)
def test_a_failing_sign_in_command_is_an_error(
  storage, monkeypatch, returncode, stdout, stderr, said
):
  _fake_command(monkeypatch, returncode, stdout, stderr)

  response = _session(storage, account="alice")

  assert response.status_code == 502
  assert said in response.json()["error"]


def test_a_result_with_a_part_not_accepted_is_an_error(storage, monkeypatch):
  _fake_command(monkeypatch, stdout='{"local_storage": {"k": "v"}}')

  response = _session(storage, account="alice", accepts=["headers"])

  assert response.status_code == 502
  assert "local_storage" in response.json()["error"]


def test_a_session_level_app_that_is_not_running_is_an_error(storage, monkeypatch):
  calls = _fake_command(monkeypatch)
  _ok(storage, "stop", STORAGE)

  response = _session(storage, account="alice")

  assert response.status_code == 400
  assert "not running" in response.json()["error"]
  assert calls == []


def test_a_session_level_route_names_no_headers(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _bundle(host, STORAGE, STORAGE_MANIFEST)
  _ok(host, "load", STORAGE)
  _ok(host, "config", STORAGE, "route.main=home")
  _ok(host, "start", STORAGE)

  put = next(c for c in fake.calls if c[0] == "PUT")
  assert put[2]["sign_in"] == {
    "level": "session",
    "header_names": [],
    "accounts": ["alice"],
    "open_paths": [],
  }


PHOTOS = "net.test.photos"
PHOTOS_MANIFEST = """\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "alpine:latest"
routes = { main = { port = "9000" } }

[sign_in]
open_paths = ["/api/", "/.well-known/photos"]
"""


def test_an_app_with_only_open_paths_sends_them_and_refuses_accounts(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _bundle(host, PHOTOS, PHOTOS_MANIFEST)
  _ok(host, "load", PHOTOS)
  _ok(host, "config", PHOTOS, "route.main=home")
  _ok(host, "start", PHOTOS)

  put = next(c for c in fake.calls if c[0] == "PUT")
  assert put[2]["sign_in"] == {
    "level": None,
    "header_names": [],
    "accounts": [],
    "open_paths": ["/api/", "/.well-known/photos"],
  }
  assert _start(host, PHOTOS).json() == {}
  refused = _start(host, PHOTOS, account="alice").json()
  assert refused == {"refused": f"{PHOTOS}'s [sign_in] has no level, only open_paths"}
  assert "no level" in host.run("sign-in", "test", PHOTOS, "alice").stderr


@pytest.mark.parametrize(
  "printed",
  [
    {"expires_in": 0},
    {"expires_in": 10**400},
    {"expires_in": "60"},
    {"entry_path": "//elsewhere.example/"},
    {"entry_path": "/ok\r\nX-Injected: 1"},
    {"session": "yes"},
    {"refused": 1},
    {"cookies": {"name": 1}},
    {"tokens": {}},
  ],
)
def test_a_result_the_adr_does_not_allow_is_an_error(storage, monkeypatch, printed):
  _fake_command(monkeypatch, stdout=json.dumps(printed))

  response = _session(storage, account="alice")

  assert response.status_code == 502


def test_a_session_start_for_another_host_is_sent_on_whole(host, monkeypatch):
  printed = {"local_storage": {"k": "v"}, "session": True}
  calls = _fake_ssh(monkeypatch, stdout=json.dumps(printed))
  request = {
    "do": "start",
    "app": "net.test.far",
    "account": "alice",
    "session_id": "s1",
    "origin": "https://far.home.example",
    "accepts": ACCEPTS,
  }

  response = _client(host).post("/sign-in", json=request | {"host": "harbor.local"})

  assert response.json() == printed
  [(_, sent)] = calls
  assert json.loads(sent) == request


@pytest.mark.parametrize(
  "bad",
  [
    {"accepts": "headers"},
    {"accepts": 123},
    {"origin": "javascript:alert(1)"},
    {"origin": "https://s.home.example\r\nX: 1"},
  ],
)
def test_bad_accepts_or_origin_is_refused(storage, monkeypatch, bad):
  calls = _fake_command(monkeypatch)

  response = _session(storage, account="alice", **bad)

  assert response.status_code == 400
  assert calls == []


def test_extra_keys_are_not_forwarded_to_sign_in_command(storage, monkeypatch):
  calls = _fake_command(monkeypatch, stdout='{"session": true}')

  response = _session(storage, account="alice", extra="smuggled", user="root")

  assert response.status_code == 200
  [(_, sent)] = calls
  assert "extra" not in sent and "user" not in sent


SERVICE_APP = "net.test.service"
SERVICE_MANIFEST = """\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "python:3.13-alpine"
routes = { main = { port = "9002" } }
ports = { sign-in = { port = "9100", type = "sign_in" } }

[sign_in]
level = "session"
service = "main"
accounts = ["alice"]
"""
TOKEN = "0123456789abcdef0123456789abcdef"


def _http(status, body, head=""):
  return f"HTTP/1.0 {status} X\r\n{head}\r\n".encode() + body


class FakeService:
  def __init__(self, secret):
    self.secret = secret
    self.now = 1000.0
    self.asked = []
    self.raw = None
    self.piece = 65536
    self.delay = 0.0
    self.refuses = False
    self.answers = {
      "start": {"local_storage": {"k": "v"}, "session": True},
      "end": {},
      "describe": {"open": ["/", "/favicon.ico"], "login": ["/api/login"]},
    }

  def monotonic(self):
    return self.now

  def create_connection(self, address, timeout):
    if self.refuses:
      raise ConnectionRefusedError(61, "Connection refused")
    return _FakeSocket(self, address, timeout)

  def respond(self, sent):
    head, _, body = sent.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    headers = dict(line.split(": ", 1) for line in lines[1:])
    asked = json.loads(body)
    self.asked[-1] |= {"line": lines[0], "headers": headers, "asked": asked}
    if headers.get("Authorization") != f"Bearer {self.secret}":
      return _http(401, b'{"error": "only kelso may ask"}')
    if self.raw is not None:
      return self.raw
    do = asked["do"]
    answer = self.answers[do] if do in self.answers else self._check(asked)
    if not isinstance(answer, bytes):
      answer = json.dumps(answer).encode()
    return _http(200, answer)

  def _check(self, asked):
    scheme, _, token = asked["headers"].get("authorization", "").partition(" ")
    if scheme != "Bearer":
      token = parse_qs(asked["query"]).get("api_key", [""])[0]
    if token != TOKEN:
      return {"refused": "not a token the app knows"}
    return {
      "session": "t-1",
      "account": "alice",
      "valid_for": 300,
      "match": [
        {"header": "authorization", "contains": f"Bearer {token}"},
        {"query": "api_key", "equals": token},
      ],
    }


class _FakeSocket:
  def __init__(self, service, address, timeout):
    self.service = service
    self.sent = b""
    self.answer = None
    service.asked.append({"address": address, "timeout": timeout})

  def __enter__(self):
    return self

  def __exit__(self, *_):
    return False

  def settimeout(self, timeout):
    pass

  def sendall(self, data):
    self.sent += data

  def recv(self, size):
    if self.answer is None:
      self.answer = self.service.respond(self.sent)
    self.service.now += self.service.delay
    piece = self.answer[: min(size, self.service.piece)]
    self.answer = self.answer[len(piece) :]
    return piece


@pytest.fixture
def service(host, monkeypatch):
  _bundle(host, SERVICE_APP, SERVICE_MANIFEST)
  _ok(host, "load", SERVICE_APP)
  _ok(host, "config", SERVICE_APP, "route.main=home")
  _ok(host, "start", SERVICE_APP)
  secret = _ok(host, "secret", "reveal", SERVICE_APP, "sign_in_secret").strip()
  fake = FakeService(secret)
  monkeypatch.setattr(sign_in, "time", fake)
  monkeypatch.setattr(sign_in, "_running", {})
  monkeypatch.setattr(
    "kelso.lib.sign_in.socket.create_connection", fake.create_connection
  )
  return fake


def _port(host) -> int:
  ports = KelsoCtx(load_config_file(host.config)).kelso_db.list_ports(SERVICE_APP)
  return ports["sign-in"]["host_port"]


def _ask(host, do, **more):
  return _client(host).post("/sign-in", json={"do": do, "app": SERVICE_APP, **more})


def _start_service(host):
  return _ask(host, "start", account="alice", session_id="s1", accepts=ACCEPTS)


CHECK = {
  "method": "GET",
  "path": "/api/poster",
  "query": f"api_key={TOKEN}&w=300",
  "headers": {"user-agent": "Roku/DVP-12.5"},
  "client": "203.0.113.7",
}


def test_a_service_answers_all_four_requests_with_kelsos_secret(host, service):
  assert _start_service(host).json() == service.answers["start"]
  assert _ask(host, "end", session_id="s1").json() == {}
  assert _ask(host, "describe").json() == service.answers["describe"]
  checked = _ask(host, "check", **CHECK, body="never sent", account="root")
  assert checked.json()["session"] == "t-1"
  bearer = CHECK | {"query": "", "headers": {"authorization": f"Bearer {TOKEN}"}}
  assert _ask(host, "check", **bearer).json()["account"] == "alice"

  asked = service.asked[3]
  assert asked["address"] == ("127.0.0.1", _port(host))
  assert asked["line"] == "POST /sign-in HTTP/1.0"
  assert asked["asked"] == {"do": "check", "app": SERVICE_APP, **CHECK}
  assert [a["timeout"] for a in service.asked] == [15, 15, 2, 2, 2]
  assert len(service.secret) == 32
  compose = (host.root / "var/run" / SERVICE_APP / "compose.yml").read_text()
  assert service.secret not in compose
  assert "KLSO_SIGN_IN_SECRET: ${__KELSO_CONFIG__sign_in_secret}" in compose


def test_a_service_without_kelsos_secret_fails_closed(host, service):
  service.secret = "an old secret"

  started = _start_service(host)
  assert started.status_code == 502
  assert "(HTTP 401): only kelso may ask" in started.json()["error"]
  assert "only kelso may ask" in _ask(host, "check", **CHECK).json()["refused"]


@pytest.mark.parametrize("leak", ["header", "answer"])
def test_kelsos_secret_never_reaches_an_error_or_the_log(host, service, caplog, leak):
  if leak == "header":
    secret = "line\r\nX-Injected: 1"
    ctx = KelsoCtx(load_config_file(host.config))
    ctx.app_store(SERVICE_APP).set_config("sign_in_secret", True, secret)
  else:
    secret = service.secret
    service.raw = _http(500, json.dumps({"error": f"bad {secret}"}).encode())

  started = _start_service(host)
  checked = _ask(host, "check", **CHECK)

  assert started.status_code == 502 and "refused" in checked.json()
  for shown in (started.text, checked.text, caplog.text):
    assert secret not in shown
  assert service.asked == [] if leak == "header" else len(service.asked) == 2


def test_a_stopped_service_is_not_sent_the_secret(host, service):
  assert _ask(host, "describe").json() == service.answers["describe"]
  _ok(host, "stop", SERVICE_APP)
  service.now += sign_in.RUNNING_SECONDS - 1
  assert _ask(host, "describe").json() == service.answers["describe"]

  service.now += 2
  started = _start_service(host)
  assert started.status_code == 400
  assert "not running" in started.json()["error"]
  assert "not running" in _ask(host, "describe").json()["refused"]
  assert len(service.asked) == 2


MIB = sign_in.MAX_ANSWER


@pytest.mark.parametrize(
  "fails, said",
  [
    ({"delay": 0.5, "piece": 1}, "did not answer in 2 seconds"),
    ({"delay": 3}, "did not answer in 2 seconds"),
    ({"refuses": True}, "could not be reached: [Errno 61] Connection refused"),
    ({"raw": _http(200, b"signed in")}, "did not answer a JSON object"),
    ({"raw": _http(200, b"[]")}, "did not answer a JSON object"),
    ({"raw": _http(500, b'{"error": "it broke"}')}, "(HTTP 500): it broke"),
    ({"raw": _http(201, b"{}")}, "(HTTP 201)"),
    ({"raw": b"SSH-2.0-OpenSSH\r\n\r\n"}, "did not answer HTTP"),
    ({"raw": b"HTTP/1.0 200 OK\r\n"}, "without an HTTP answer"),
    ({"raw": _http(200, b"{}", "Content-Length: 9\r\n")}, "before the end"),
    ({"raw": _http(200, b"{}", "Content-Length: x\r\n")}, "not a number"),
    ({"raw": _http(200, b" " * (MIB + 1))}, "more than 1 MiB"),
    ({"raw": _http(200, b"", f"Content-Length: {MIB + 1}\r\n")}, "more than 1 MiB"),
    ({"raw": _http(200, b"{}", "X: " + "y" * 70000 + "\r\n")}, "over 64 KiB"),
  ],
)
@pytest.mark.parametrize("do", ["describe", "check"])
def test_a_service_that_fails_is_refused_and_logged(
  host, service, caplog, do, fails, said
):
  for name, value in fails.items():
    setattr(service, name, value)

  response = _ask(host, do, **(CHECK if do == "check" else {}))

  assert response.status_code == 200
  assert said in response.json()["refused"]
  assert said in caplog.text


def test_an_answer_of_exactly_the_limit_is_read(host, service):
  service.raw = _http(200, b"{}" + b" " * (MIB - 2))
  assert _ask(host, "describe").json() == {}


@pytest.mark.parametrize("do, slow", [("start", False), ("describe", True)])
def test_one_deadline_covers_the_whole_exchange(host, service, do, slow):
  service.delay, service.piece = 0.1, 2
  more = {"account": "alice", "session_id": "s1", "accepts": ACCEPTS}

  response = _ask(host, do, **(more if do == "start" else {}))

  assert ("did not answer in 2 seconds" in response.text) is slow
  assert service.now - 1000.0 < (2.1 if slow else 15)


def test_a_result_kelso_cannot_read_is_refused(host, service, monkeypatch):
  def broken(result):
    raise KeyError("x")

  monkeypatch.setattr(sign_in, "_check_describe", broken)
  assert "could not read" in _ask(host, "describe").json()["refused"]


@pytest.mark.parametrize(
  "do, answer, said",
  [
    ("describe", {"open": ["/"], "closed": ["/x"]}, "cannot hold: closed"),
    ("describe", {"open": "/"}, "not a list of patterns"),
    ("describe", {"ignore_case": "yes"}, "ignore_case"),
    ("describe", {"open": ["web/*"]}, "does not start with /"),
    ("describe", {"open": ["/" + "a" * 256]}, "over 256 characters"),
    ("describe", {"open": [f"/{i}" for i in range(65)]}, "more than 64"),
    ("describe", {"login": ["/(?=admin)"]}, "a character open_paths"),
    ("describe", {"login": ["/a\\\\(?i)"]}, "a character open_paths"),
    ("describe", {"login": ["/a//b"]}, "empty"),
    ("describe", {"login": ["/a/../b"]}, ". or .."),
    ("describe", {"login": ["/a**b"]}, "** other than"),
    ("describe", {"login": ["/**/a"]}, "** other than"),
    ("describe", {"login": ["/*a*b*"]}, "more than 2 *"),
    ("describe", {"open": ["/**"]}, "matches every path"),
    ("describe", {"login": ["/*/**"]}, "matches every path"),
    ("check", {"token": TOKEN}, "keys other than"),
    ("check", {"refused": "no", "session": "t-1"}, "refused beside"),
    ("check", {"valid_for": 301}, "300 at most"),
    ("check", {"valid_for": True}, "300 at most"),
    ("check", {"session": "a b"}, "session that is not"),
    ("check", {"account": ""}, "account that is not"),
    ("check", {"account": "a\nb"}, "account that is not"),
    ("check", {"match": []}, "list of 1 to 8"),
    ("check", {"match": [{"query": "api_key", "equals": TOKEN}] * 9}, "1 to 8"),
    ("check", {"match": [{"query": "api_key", "equals": "short"}]}, "a matcher"),
    ("check", {"match": [{"header": "x", "equals": TOKEN}]}, "a matcher"),
    ("check", {"match": [{"header": "a b", "contains": TOKEN}]}, "a matcher"),
    ("check", {"match": [{"header": "K", "contains": TOKEN}]}, "a matcher"),
    ("check", {"match": [{"query": "api key", "equals": TOKEN}]}, "a matcher"),
    ("check", {"match": [{"query": "key", "equals": TOKEN}]}, "does not satisfy"),
    (
      "check",
      {"match": [{"header": "authorization", "contains": TOKEN}]},
      "does not satisfy",
    ),
    (
      "check",
      {
        "match": [
          {"query": "api_key", "equals": TOKEN},
          {"header": "x-other", "contains": "an unrelated literal"},
        ]
      },
      "not all the same credential",
    ),
  ],
)
def test_a_result_the_protocol_does_not_allow_is_refused(
  host, service, do, answer, said
):
  good = service._check(CHECK) if do == "check" else {}
  service.answers[do] = good | answer

  response = _ask(host, do, **(CHECK if do == "check" else {}))

  assert response.status_code == 200
  assert said in response.json()["refused"]


@pytest.mark.parametrize(
  "bad",
  [
    {"client": None},
    {"client": 123},
    {"client": "nope"},
    {"method": "get"},
    {"path": "api"},
    {"path": "/a b"},
    {"query": None},
    {"query": "a=1 2"},
    {"headers": {"User-Agent": "x"}},
    {"headers": {"x": "a\r\nb: c"}},
    {"headers": "x: y"},
  ],
)
def test_a_bad_check_is_an_error_that_never_reaches_the_service(host, service, bad):
  request = {k: v for k, v in (CHECK | bad).items() if v is not None}

  response = _ask(host, "check", **request)

  assert response.status_code == 400
  assert service.asked == []


@pytest.mark.parametrize("do", ["describe", "check"])
def test_an_app_without_a_service_is_not_asked_describe_or_check(storage, do):
  response = _client(storage).post("/sign-in", json={"do": do, "app": STORAGE, **CHECK})

  assert response.status_code == 400
  assert "command, not a sign-in service" in response.json()["error"]
