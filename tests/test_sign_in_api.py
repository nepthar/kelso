import io
import json
import subprocess
import urllib.error
from email.message import Message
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
image = "alpine:latest"
routes = { main = { port = "9002" } }

[run.answers]
image = "python:3.13-alpine"
ports = { sign-in = { port = "9100", type = "sign_in" } }

[sign_in]
level = "session"
service = "answers"
accounts = ["alice"]
"""
TOKEN = "0123456789abcdef0123456789abcdef"


class FakeService:
  """What demo-apps/net.klso.demo-login-service.klso.md's service.py answers."""

  def __init__(self, secret):
    self.secret = secret
    self.asked = []
    self.status = 200
    self.answers = {
      "start": {"local_storage": {"k": "v"}, "session": True},
      "end": {},
      "describe": {"open": ["/", "/favicon\\.ico"], "login": ["/api/login"]},
    }

  def open(self, request, timeout):
    asked = json.loads(request.data)
    self.asked.append((request.full_url, asked, timeout))
    if request.get_header("Authorization") != f"Bearer {self.secret}":
      return self._fail(401, "only kelso may ask")
    if self.status != 200:
      return self._fail(self.status, "it broke")
    if asked["do"] in self.answers:
      answer = self.answers[asked["do"]]
    else:
      answer = self._check(asked)
    return io.BytesIO(
      answer if isinstance(answer, bytes) else json.dumps(answer).encode()
    )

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

  def _fail(self, status, why):
    body = io.BytesIO(json.dumps({"error": why}).encode())
    raise urllib.error.HTTPError("http://x", status, why, Message(), body)


@pytest.fixture
def service(host, monkeypatch):
  _bundle(host, SERVICE_APP, SERVICE_MANIFEST)
  _ok(host, "load", SERVICE_APP)
  _ok(host, "config", SERVICE_APP, "route.main=home")
  _ok(host, "start", SERVICE_APP)
  secret = _ok(host, "secret", "reveal", SERVICE_APP, "sign_in_secret").strip()
  fake = FakeService(secret)
  monkeypatch.setattr(sign_in.opener, "open", fake.open)
  return fake


def _port(host) -> int:
  ports = KelsoCtx(load_config_file(host.config)).kelso_db.list_ports(SERVICE_APP)
  return ports["sign-in"]["host_port"]


def _ask(host, do, **more):
  return _client(host).post("/sign-in", json={"do": do, "app": SERVICE_APP, **more})


CHECK = {
  "method": "GET",
  "path": "/api/poster",
  "query": f"api_key={TOKEN}&w=300",
  "headers": {"user-agent": "Roku/DVP-12.5"},
  "client": "203.0.113.7",
}


def test_a_service_answers_all_four_requests_with_kelsos_secret(host, service):
  started = _ask(host, "start", account="alice", session_id="s1", accepts=ACCEPTS)
  assert started.json() == service.answers["start"]
  assert _ask(host, "end", session_id="s1").json() == {}
  assert _ask(host, "describe").json() == service.answers["describe"]
  checked = _ask(host, "check", **CHECK, body="never sent", account="root")
  assert checked.json()["session"] == "t-1"
  bearer = CHECK | {"query": "", "headers": {"authorization": f"Bearer {TOKEN}"}}
  assert _ask(host, "check", **bearer).json()["account"] == "alice"

  url, asked, _ = service.asked[3]
  assert url == f"http://127.0.0.1:{_port(host)}/sign-in"
  assert asked == {"do": "check", "app": SERVICE_APP, **CHECK}
  assert [timeout for _, _, timeout in service.asked] == [15, 15, 2, 2, 2]
  assert len(service.secret) == 32
  compose = (host.root / "var/run" / SERVICE_APP / "compose.yml").read_text()
  assert service.secret not in compose
  assert "KLSO_SIGN_IN_SECRET: ${__KELSO_CONFIG__sign_in_secret}" in compose


def test_a_service_without_kelsos_secret_fails_closed(host, service):
  service.secret = "an old secret"

  started = _ask(host, "start", account="alice", session_id="s1", accepts=ACCEPTS)
  assert started.status_code == 502
  assert "(HTTP 401): only kelso may ask" in started.json()["error"]
  assert "only kelso may ask" in _ask(host, "check", **CHECK).json()["refused"]


@pytest.mark.parametrize(
  "fails, said",
  [
    (TimeoutError(), "did not answer in 2 seconds"),
    (urllib.error.URLError(TimeoutError()), "did not answer in 2 seconds"),
    (urllib.error.URLError(ConnectionRefusedError()), "is it running?"),
    (b"signed in", "did not answer a JSON object"),
    (b"[]", "did not answer a JSON object"),
    (500, "(HTTP 500): it broke"),
  ],
)
@pytest.mark.parametrize("do", ["describe", "check"])
def test_a_service_that_fails_is_refused_and_logged(
  host, service, monkeypatch, caplog, do, fails, said
):
  if isinstance(fails, int):
    service.status = fails
  elif isinstance(fails, bytes):
    service.answers[do] = fails
  else:

    def open_(request, timeout):
      raise fails

    monkeypatch.setattr(sign_in.opener, "open", open_)

  response = _ask(host, do, **(CHECK if do == "check" else {}))

  assert response.status_code == 200
  assert said in response.json()["refused"]
  assert said in caplog.text


@pytest.mark.parametrize(
  "do, answer, said",
  [
    ("describe", {"open": ["/"], "closed": ["/x"]}, "cannot hold: closed"),
    ("describe", {"open": "/"}, "not a list of patterns"),
    ("describe", {"ignore_case": "yes"}, "ignore_case"),
    ("describe", {"open": ["web/.*"]}, "does not start with /"),
    ("describe", {"open": ["/" + "a" * 256]}, "over 256 characters"),
    ("describe", {"open": [f"/{i}" for i in range(65)]}, "more than 64"),
    ("describe", {"login": ["/(?=admin)"]}, "lookaround"),
    ("describe", {"login": ["/(a)\\1"]}, "backreference"),
    ("describe", {"login": ["/(?i)web"]}, "inline flag"),
    ("describe", {"open": ["/web/("]}, "/web/("),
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
    ("check", {"match": [{"query": "key", "equals": TOKEN}]}, "does not satisfy"),
    (
      "check",
      {"match": [{"header": "authorization", "contains": TOKEN}]},
      "does not satisfy",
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
    {"client": "nope"},
    {"method": "get"},
    {"path": "api"},
    {"path": "/a b"},
    {"query": "a=1 2"},
    {"headers": {"User-Agent": "x"}},
    {"headers": {"x": "a\r\nb: c"}},
    {"headers": "x: y"},
  ],
)
def test_a_bad_check_is_an_error_that_never_reaches_the_service(host, service, bad):
  response = _ask(host, "check", **(CHECK | bad))

  assert response.status_code == 400
  assert service.asked == []


@pytest.mark.parametrize("do", ["describe", "check"])
def test_an_app_without_a_service_is_not_asked_describe_or_check(storage, do):
  response = _client(storage).post("/sign-in", json={"do": do, "app": STORAGE, **CHECK})

  assert response.status_code == 400
  assert "command, not a sign-in service" in response.json()["error"]
