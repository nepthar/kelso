import pytest
from fastapi.testclient import TestClient

from kelso.daemon.gateway_api import create_gateway_app
from kelso.lib.config import GATEWAY_APP, load_config_file
from kelso.lib.connections import MOUNT_KINDS
from kelso.lib.kelso import KelsoCtx
from tests.test_gateway_provider import GATEWAY, RECIPES, RECIPES_MANIFEST, _bundle, _ok


@pytest.fixture
def host(kelso_env):
  with kelso_env.config.open("a") as f:
    f.write('\n[gateway_provider.home]\nkind = "kelso-gw"\ndomain = "home.example"\n')
  _bundle(kelso_env, GATEWAY_APP, GATEWAY)
  _bundle(kelso_env, RECIPES, RECIPES_MANIFEST)
  _ok(kelso_env, "load", GATEWAY_APP)
  _ok(kelso_env, "load", RECIPES)
  return kelso_env


def _client(kelso_env) -> TestClient:
  return TestClient(
    create_gateway_app(lambda: KelsoCtx(load_config_file(kelso_env.config)))
  )


def test_a_gateway_routed_app_gives_the_values_its_sign_in_references(host):
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  secret = _ok(host, "secret", "reveal", RECIPES, "proxy_secret").strip()

  response = _client(host).get(f"/sign-in/{RECIPES}/secrets")

  assert response.status_code == 200
  assert response.json() == {"values": {"proxy_secret": secret}}


def test_an_app_off_the_gateway_is_refused(host):
  assert _client(host).get(f"/sign-in/{RECIPES}/secrets").status_code == 403


def test_an_app_without_sign_in_is_refused(host):
  _ok(host, "config", GATEWAY_APP, "subdomain=gw")

  assert _client(host).get(f"/sign-in/{GATEWAY_APP}/secrets").status_code == 403


def test_an_unknown_app_is_not_found(host):
  assert _client(host).get("/sign-in/net.test.nope/secrets").status_code == 404


def test_the_gateway_api_serves_nothing_of_the_admin_api(host):
  client = _client(host)

  assert client.get("/apps").status_code == 404
  assert client.get("/version").status_code == 404
  assert client.post("/jobs", json={}).status_code == 404


def test_the_gateway_connection_cannot_see_the_admin_socket(host):
  config = load_config_file(host.config)
  mounted = MOUNT_KINDS["kelso.gateway"].host_path(config)

  assert config.gateway_socket_path.parent == mounted
  assert config.admin_socket_path.parent != mounted
  assert mounted not in config.admin_socket_path.parents
