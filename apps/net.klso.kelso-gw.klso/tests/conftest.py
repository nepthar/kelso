import os
import sys
import tempfile
from pathlib import Path

import pytest

_tmp = Path(tempfile.mkdtemp())
os.environ.update(
  GW_DATA=str(_tmp),
  GW_TRAEFIK=str(_tmp / "traefik"),
  GW_DOMAIN="example.com",
  GW_API_TOKEN="test-api-token",
)
sys.path.insert(0, str(Path(__file__).parent.parent / "gw"))

import db  # noqa: E402
import server  # noqa: E402
import throttle  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import apps  # noqa: E402

ADMIN_PASSWORD = "correct horse battery"
MEALIE_SIGN_IN = {
  "level": "header",
  "header_names": ["X-Forwarded-User", "X-Mealie-Reverse-Proxy-Secret"],
  "accounts": ["admin", "family"],
}


@pytest.fixture(autouse=True)
def gateway(tmp_path, monkeypatch):
  (tmp_path / "traefik").mkdir()
  monkeypatch.setattr(apps, "TRAEFIK", tmp_path / "traefik")
  monkeypatch.setattr(apps, "DOMAIN", "example.com")
  monkeypatch.setattr(server, "API_TOKEN", "test-api-token")
  monkeypatch.setattr(server, "ADMIN_PASSWORD", ADMIN_PASSWORD)
  monkeypatch.setattr(
    apps,
    "_kelsod",
    lambda method, path, payload=None, timeout=5: {
      "headers": {
        "X-Forwarded-User": payload["account"],
        "X-Mealie-Reverse-Proxy-Secret": "s3",
      },
      "entry_path": "",
    },
  )
  apps.sign_in_cache.clear()
  throttle.failures.clear()
  server.codes.clear()
  server.handoffs.clear()
  server.written.clear()
  server._app_session_locks.clear()
  server._end_failed.clear()
  db.migrate(tmp_path / "gateway.db")
  db.connect(tmp_path / "gateway.db")
  db.set_host_token("test-api-token")
  db.settings.update(attempts_per_minute=3, attempts_per_minute_global=10)
  return tmp_path


def add_mealie():
  db.put_route(
    "mealie",
    "net.klso.mealie",
    "example.com",
    "127.0.0.1",
    41003,
    "http",
    MEALIE_SIGN_IN,
    "kelso",
  )
  apps.write_traefik(db.all_access())


def add_wiki():
  db.put_route(
    "wiki", "net.klso.wiki", "example.com", "10.0.0.5", 41004, "http", None, "kelso"
  )
  apps.write_traefik(db.all_access())


@pytest.fixture
def visitor():
  return TestClient(server.visitor, follow_redirects=False)


@pytest.fixture
def admin():
  client = TestClient(
    server.admin,
    base_url="https://gw.test",
    follow_redirects=False,
    headers={"origin": "https://gw.test"},
  )
  signed = client.post("/admin/sign-in", data={"password": ADMIN_PASSWORD})
  assert signed.status_code == 303
  return client


@pytest.fixture
def api():
  return TestClient(
    server.admin,
    base_url="https://gw.test",
    follow_redirects=False,
    headers={"authorization": "Bearer test-api-token"},
  )
