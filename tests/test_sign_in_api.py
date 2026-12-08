import pytest
from fastapi.testclient import TestClient

from kelso.daemon.sign_in_api import create_sign_in_app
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


def test_start_sign_in_returns_resolved_headers_and_entry_path(host):
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  secret = _ok(host, "secret", "reveal", RECIPES, "proxy_secret").strip()

  response = _client(host).post(f"/sign-in/{RECIPES}/start", json={"account": "family"})

  assert response.status_code == 200
  assert response.json() == {
    "headers": {
      "X-Forwarded-User": "family",
      "X-Proxy-Secret": secret,
    },
    "entry_path": "/login?redirect=${return_path}",
  }


def test_an_app_off_the_gateway_is_refused(host):
  response = _client(host).post(f"/sign-in/{RECIPES}/start", json={"account": "family"})
  assert response.status_code == 403


def test_an_app_without_sign_in_is_refused(host):
  _ok(host, "config", GATEWAY_APP, "subdomain=gw")

  response = _client(host).post(
    f"/sign-in/{GATEWAY_APP}/start", json={"account": "admin"}
  )
  assert response.status_code == 403


def test_an_unknown_app_is_not_found(host):
  response = _client(host).post(
    "/sign-in/net.test.nope/start", json={"account": "family"}
  )
  assert response.status_code == 404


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
