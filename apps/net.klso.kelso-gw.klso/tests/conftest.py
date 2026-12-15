import ipaddress
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[3] / "shared-ui"))
sys.path.insert(0, str(Path(__file__).parent.parent / "gw"))

import db  # noqa: E402
import traefik  # noqa: E402
from server import Config, Gateway  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from throttle import Kind  # noqa: E402

ADMIN_PASSWORD = "correct horse battery"
LAN = "10.0.0.9"
DOCKER_GATEWAY = "172.18.0.1"
MEALIE_SIGN_IN = {
  "level": "header",
  "header_names": ["X-Forwarded-User", "X-Mealie-Reverse-Proxy-Secret"],
  "accounts": ["admin", "family", "steve"],
}


def default_kelsod(method, path, payload=None, timeout=5):
  return {
    "headers": {
      "X-Forwarded-User": payload["account"],
      "X-Mealie-Reverse-Proxy-Secret": "s3",
    },
    "entry_path": "",
  }


@pytest.fixture
def gateway(tmp_path):
  (tmp_path / "traefik").mkdir()
  cfg = Config(
    data_dir=tmp_path,
    traefik_dir=tmp_path / "traefik",
    domain="example.com",
    api_token="test-api-token",
    admin_password=ADMIN_PASSWORD,
    access_log=tmp_path / "access.log",
    docker_gateways=frozenset({ipaddress.ip_address(DOCKER_GATEWAY)}),
  )
  db.migrate(cfg.db_path)
  gw = Gateway(cfg, kelsod_transport=default_kelsod)
  gw.store.set_host_token(cfg.api_token)
  gw.throttle.limits = dict.fromkeys(Kind, 3)
  # A random salt would put two of a test's visitors in one bin now and then.
  gw.throttle.salt = b"test"
  yield gw
  gw.close()


def add_mealie(gw: Gateway, auth: bool = True):
  gw.store.put_route(
    "mealie",
    "net.klso.mealie",
    "example.com",
    "127.0.0.1",
    41003,
    "http",
    MEALIE_SIGN_IN,
    "kelso",
  )
  if not auth:
    gw.store.set_auth("net.klso.mealie", False)
  gw.write_traefik()


def add_wiki(gw: Gateway, auth: bool = True):
  gw.store.put_route(
    "wiki", "net.klso.wiki", "example.com", "10.0.0.5", 41004, "http", None, "kelso"
  )
  if not auth:
    gw.store.set_auth("net.klso.wiki", False)
  gw.write_traefik()


def assert_our_cookie(response, name: str) -> None:
  [cookie] = [c for c in response.headers.get_list("set-cookie") if c.startswith(name)]
  flags = {flag.strip().lower() for flag in cookie.split(";")[1:]}
  assert {"secure", "httponly", "samesite=lax", "path=/"} <= flags
  assert not any(flag.startswith("domain") for flag in flags)


# What Traefik's admin entry point adds; the admin service answers nothing
# without it.
def by_admin_port(gw: Gateway) -> dict:
  return {traefik.ADMIN_HEADER: gw.admin_key}


def new_visitor(gw: Gateway) -> TestClient:
  return TestClient(
    gw.visitor, follow_redirects=False, headers={"x-forwarded-for": LAN}
  )


@pytest.fixture
def visitor(gateway):
  return new_visitor(gateway)


@pytest.fixture
def admin(gateway):
  client = TestClient(
    gateway.admin,
    base_url="https://gw.test",
    follow_redirects=False,
    headers={"origin": "https://gw.test"} | by_admin_port(gateway),
  )
  signed = client.post("/admin/sign-in", data={"password": ADMIN_PASSWORD})
  assert signed.status_code == 303
  return client


@pytest.fixture
def api(gateway):
  return TestClient(
    gateway.admin,
    base_url="https://gw.test",
    follow_redirects=False,
    headers={"authorization": "Bearer test-api-token"} | by_admin_port(gateway),
  )
