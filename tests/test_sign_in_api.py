import json
import subprocess

import pytest
from fastapi.testclient import TestClient

from kelso.daemon.sign_in_api import create_sign_in_app
from kelso.lib import activity
from kelso.lib import sign_in as sign_in_lib
from kelso.lib.apps import AppID
from kelso.lib.config import GATEWAY_APP, load_config_file
from kelso.lib.connections import MOUNT_KINDS
from kelso.lib.kelso import KelsoCtx
from kelso.operations import sign_in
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
  request = {
    "do": "start",
    "app": str(app),
    "route": "main",
    "accepts": ["headers"],
    **more,
  }
  return _client(host).post("/sign-in", json=request)


def test_start_gives_an_accounts_headers_and_entry_path(host):
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  secret = _ok(host, "secret", "reveal", RECIPES, "proxy_secret").strip()

  ctx = KelsoCtx(load_config_file(host.config))
  before = activity.list_runs(ctx)
  response = _start(host, RECIPES, app_account="family", app_session_id="k3Jx0pQ9vTz1")

  assert response.status_code == 200
  assert response.json() == {
    "headers": {
      "X-Forwarded-User": "family",
      "X-Proxy-Secret": secret,
    },
    "entry_path": "/login?redirect=${return_path}",
  }
  assert activity.list_runs(KelsoCtx(load_config_file(host.config))) == before
  assert _start(host, RECIPES).json() == {}
  ended = {
    "do": "end",
    "app": str(RECIPES),
    "route": "main",
    "app_session_id": "k3Jx0pQ9vTz1",
  }
  assert _client(host).post("/sign-in", json=ended).json() == {}


def test_start_fails_when_the_gateway_cannot_apply_headers(host):
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  request = {
    "do": "start",
    "app": str(RECIPES),
    "route": "main",
    "app_account": "family",
    "accepts": [],
  }

  response = _client(host).post("/sign-in", json=request)

  assert response.status_code == 400
  assert "headers" in response.json()["error"]


def test_an_app_off_the_gateway_is_refused(host):
  response = _start(host, RECIPES, app_account="family")

  assert response.status_code == 200
  assert "refused" in response.json()


def test_a_start_is_for_one_route_on_the_gateway(host):
  two = (
    RECIPES_MANIFEST.replace(
      "routes = { main =",
      'routes = { admin = { port = "9001" }, main =',
    )
    + '\n[sign_in.admin]\nkind = "header"\nuser_header = "X-Admin"\n'
  )
  (host.local_repo / f"{RECIPES}.klso" / "manifest.toml").write_text(two)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)

  main = _start(host, RECIPES, app_account="family").json()
  admin = _start(host, RECIPES, route="admin", app_account="family").json()
  unnamed = _client(host).post("/sign-in", json={"do": "start", "app": RECIPES})

  assert main["headers"]["X-Forwarded-User"] == "family"
  assert "route admin is not on a gateway provider" in admin["refused"]
  assert unnamed.status_code == 400 and "route" in unnamed.json()["error"]


def test_an_account_on_an_app_without_sign_in_is_refused(host):
  _ok(host, "config", GATEWAY_APP, "subdomain=gw")

  assert "refused" in _start(host, GATEWAY_APP, app_account="admin").json()


def test_an_unknown_app_is_an_error(host):
  assert _start(host, "net.test.nope", app_account="family").status_code == 400


def test_a_bad_session_id_is_an_error(host):
  response = _start(host, RECIPES, app_account="family", app_session_id="a b; c")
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

  monkeypatch.setattr("kelso.daemon.sign_in.subprocess.run", run)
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

[sign_in.main]
kind = "session"

[sign_in.main.commands]
session = "sign-in"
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
    raw = kwargs.get("input")
    calls.append((command, json.loads(raw) if raw is not None else None))
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)

  monkeypatch.setattr("kelso.lib.sign_in.subprocess.run", run)
  return calls


def _session(host, **more):
  request = {
    "do": "start",
    "app": STORAGE,
    "route": "main",
    "app_session_id": "s1",
    "accepts": ACCEPTS,
  }
  return _client(host).post("/sign-in", json=request | more)


def test_a_session_kind_start_runs_the_command_with_the_request(storage, monkeypatch):
  printed = {"local_storage": {"k": "v"}, "session": True}
  calls = _fake_command(monkeypatch, stdout=json.dumps(printed))

  response = _session(storage, app_account="alice", origin="https://s.home.example")

  assert response.json() == printed
  [(command, sent)] = calls
  assert command[1:5] == ["compose", "exec", "-T", "main"]
  assert sent == {
    "do": "start",
    "app": STORAGE,
    "route": "main",
    "app_account": "alice",
    "app_session_id": "s1",
    "origin": "https://s.home.example",
    "accepts": ACCEPTS,
  }


def test_a_session_kind_end_runs_the_command(storage, monkeypatch):
  calls = _fake_command(monkeypatch)

  ended = {"do": "end", "app": STORAGE, "route": "main", "app_session_id": "s1"}
  assert _client(storage).post("/sign-in", json=ended).json() == {}
  assert calls[0][1] == ended


def test_a_session_kind_start_without_an_account_runs_nothing(storage, monkeypatch):
  calls = _fake_command(monkeypatch)

  assert _session(storage).json() == {}
  assert calls == []


def test_a_session_kind_start_checks_the_account(storage, monkeypatch):
  calls = _fake_command(monkeypatch)

  assert "refused" in _session(storage, app_account="a\x0bb").json()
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

  response = _session(storage, app_account="alice")

  assert response.status_code == 502
  assert said in response.json()["error"]


def test_a_result_with_a_part_not_accepted_is_an_error(storage, monkeypatch):
  _fake_command(monkeypatch, stdout='{"local_storage": {"k": "v"}}')

  response = _session(storage, app_account="alice", accepts=["headers"])

  assert response.status_code == 502
  assert "local_storage" in response.json()["error"]


def test_a_session_kind_app_that_is_not_running_is_an_error(storage, monkeypatch):
  calls = _fake_command(monkeypatch)
  _ok(storage, "stop", STORAGE)

  response = _session(storage, app_account="alice")

  assert response.status_code == 400
  assert "not running" in response.json()["error"]
  assert calls == []


def test_a_session_kind_route_names_no_headers(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _bundle(host, STORAGE, STORAGE_MANIFEST)
  _ok(host, "load", STORAGE)
  _ok(host, "config", STORAGE, "route.main=home")
  _ok(host, "start", STORAGE)

  put = next(c for c in fake.calls if c[0] == "PUT")
  assert put[2]["sign_in"] == {
    "kind": "session",
    "header_names": [],
    "lists_accounts": False,
    "open_paths": [],
    "login_paths": [],
    "check": None,
  }


PHOTOS = "net.test.photos"
PHOTOS_MANIFEST = """\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "alpine:latest"
routes = { main = { port = "9000" } }

[sign_in.main]
open_paths = ["/api/", "/.well-known/photos"]
login_paths = ["/auth/login"]
"""


def test_an_app_with_only_open_paths_sends_them_and_refuses_accounts(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _bundle(host, PHOTOS, PHOTOS_MANIFEST)
  _ok(host, "load", PHOTOS)
  _ok(host, "config", PHOTOS, "route.main=home")
  _ok(host, "start", PHOTOS)

  put = next(c for c in fake.calls if c[0] == "PUT")
  assert put[2]["sign_in"] == {
    "kind": None,
    "header_names": [],
    "lists_accounts": False,
    "open_paths": ["/api/", "/.well-known/photos"],
    "login_paths": ["/auth/login"],
    "check": None,
  }
  assert _start(host, PHOTOS).json() == {}
  refused = _start(host, PHOTOS, app_account="alice").json()
  assert refused == {"refused": f"{PHOTOS}'s [sign_in.main] has no kind"}
  assert "with a kind" in host.run("sign-in", "test", PHOTOS, "alice").stderr


@pytest.mark.parametrize(
  "printed",
  [
    {"expires_in": 0},
    {"expires_in": 10**400},
    {"expires_in": "60"},
    {"entry_path": "//elsewhere.example/"},
    {"entry_path": "/ok\r\nX-Injected: 1"},
    {"session": "yes"},
    {"session_token": "without-session"},
    {"session": True, "session_token": ""},
    {"session": True, "session_token": 42},
    {"refused": 1},
    {"unknown_account": True},
    {"refused": "no", "unknown_account": "yes"},
    {"cookies": {"name": 1}},
    {"tokens": {}},
  ],
)
def test_a_result_the_adr_does_not_allow_is_an_error(storage, monkeypatch, printed):
  _fake_command(monkeypatch, stdout=json.dumps(printed))

  response = _session(storage, app_account="alice")

  assert response.status_code == 502


def test_a_session_start_for_another_host_is_sent_on_whole(host, monkeypatch):
  printed = {"local_storage": {"k": "v"}, "session": True}
  calls = _fake_ssh(monkeypatch, stdout=json.dumps(printed))
  request = {
    "do": "start",
    "app": "net.test.far",
    "route": "main",
    "app_account": "alice",
    "app_session_id": "s1",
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

  response = _session(storage, app_account="alice", **bad)

  assert response.status_code == 400
  assert calls == []


def test_extra_keys_are_not_forwarded_to_sign_in_command(storage, monkeypatch):
  calls = _fake_command(monkeypatch, stdout='{"session": true}')

  response = _session(storage, app_account="alice", extra="smuggled", user="root")

  assert response.status_code == 200
  [(_, sent)] = calls
  assert "extra" not in sent and "user" not in sent


DYNAMIC = "net.test.media"
DYNAMIC_MANIFEST = """\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "alpine:latest"
routes = { main = { port = "9002" } }

[commands.sign-in]
cmd = "python /app/sign_in.py"

[commands.accounts]
cmd = "python /app/sign_in.py --list"

[sign_in.main]
kind = "session"

[sign_in.main.commands]
session = "sign-in"
accounts = "accounts"
"""


@pytest.fixture
def dynamic(host):
  _bundle(host, DYNAMIC, DYNAMIC_MANIFEST)
  _ok(host, "load", DYNAMIC)
  _ok(host, "config", DYNAMIC, "route.main=home")
  _ok(host, "start", DYNAMIC)
  return host


def test_accounts_returns_empty_or_runs_accounts_command(host, monkeypatch):
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  client = _client(host)

  # Route without commands.accounts: returns empty list.
  unlisted = client.post(
    "/sign-in", json={"do": "accounts", "app": RECIPES, "route": "main"}
  )
  assert unlisted.status_code == 200 and unlisted.json() == {"accounts": []}

  # Route with commands.accounts: runs command and parses plain lines.
  fake = _fake_gw(monkeypatch)
  _bundle(host, DYNAMIC, DYNAMIC_MANIFEST)
  _ok(host, "load", DYNAMIC)
  _ok(host, "config", DYNAMIC, "route.main=home")
  _ok(host, "start", DYNAMIC)
  put = next(c for c in fake.calls if c[0] == "PUT")
  assert put[2]["sign_in"]["lists_accounts"] is True

  calls = _fake_command(monkeypatch, stdout="alice\n\nbob\nalice\n")
  listed = client.post(
    "/sign-in", json={"do": "accounts", "app": DYNAMIC, "route": "main"}
  )
  assert listed.status_code == 200 and listed.json() == {"accounts": ["alice", "bob"]}
  assert calls[0][1] is None


def test_accounts_validates_output_and_handles_stopped_or_failing_command(
  dynamic, monkeypatch
):
  client = _client(dynamic)

  _fake_command(monkeypatch, returncode=1, stderr="db locked")
  failed = client.post(
    "/sign-in", json={"do": "accounts", "app": DYNAMIC, "route": "main"}
  )
  assert failed.status_code == 502 and "db locked" in failed.json()["error"]

  _fake_command(monkeypatch, stdout="ok\na\x0bb\n")
  ctx = KelsoCtx(load_config_file(dynamic.config))
  spec = ctx.require_loaded_spec(AppID(DYNAMIC))
  browser = sign_in_lib.route_browser(spec, "main")
  with pytest.raises(RuntimeError, match="invalid account"):
    sign_in_lib.read_accounts(spec, browser, ctx)
  bad = client.post(
    "/sign-in", json={"do": "accounts", "app": DYNAMIC, "route": "main"}
  )
  assert bad.status_code == 502 and "invalid account" in bad.json()["error"]

  _ok(dynamic, "stop", DYNAMIC)
  stopped = client.post(
    "/sign-in", json={"do": "accounts", "app": DYNAMIC, "route": "main"}
  )
  assert stopped.status_code == 400 and "not running" in stopped.json()["error"]


def test_end_after_unload_needs_no_gateway_or_session_command(host):
  ctx = KelsoCtx(load_config_file(host.config))
  assert sign_in.end(ctx, AppID("gone.app"), "main", "previous") == {}
