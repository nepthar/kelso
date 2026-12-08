import os
import sys
import tempfile
from pathlib import Path

import pytest

_tmp = Path(tempfile.mkdtemp())
os.environ.update(
  GW_DATA=str(_tmp),
  GW_APPS=str(_tmp / "apps"),
  GW_TRAEFIK=str(_tmp / "traefik"),
  GW_ATTEMPTS_PER_MINUTE="3",
  GW_ATTEMPTS_PER_MINUTE_GLOBAL="10",
  GW_ADMIN_URL="https://gw.test",
)
sys.path.insert(0, str(Path(__file__).parent.parent / "gw"))

import db  # noqa: E402
import server  # noqa: E402
import throttle  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import apps  # noqa: E402

MEALIE = """
app = "net.klso.mealie"
[[routes]]
subdomain = "mealie"
domain = "local"
address = "127.0.0.1"
port = 41003
scheme = "http"
[[routes]]
subdomain = "mealie"
domain = "example.com"
address = "127.0.0.1"
port = 41003
scheme = "http"
[sign_in]
level = "header"
user_header = "X-Forwarded-User"
headers = { X-Mealie-Reverse-Proxy-Secret = "${proxy_secret}" }
accounts = ["admin", "family"]
"""

WIKI = """
app = "net.klso.wiki"
[[routes]]
subdomain = "wiki"
domain = "local"
address = "10.0.0.5"
port = 41004
scheme = "http"
"""


@pytest.fixture(autouse=True)
def gateway(tmp_path, monkeypatch):
  (tmp_path / "apps").mkdir()
  (tmp_path / "traefik").mkdir()
  monkeypatch.setattr(apps, "APPS_DIR", tmp_path / "apps")
  monkeypatch.setattr(apps, "TRAEFIK", tmp_path / "traefik")
  monkeypatch.setattr(apps, "_kelsod", lambda path: {"values": {"proxy_secret": "s3"}})
  for state in (apps.loaded, apps.values, apps._by_file):
    state.clear()
  apps._seen = None
  throttle.failures.clear()
  server.codes.clear()
  server.written.clear()
  db.migrate(tmp_path / "gateway.db")
  db.connect(tmp_path / "gateway.db")
  return tmp_path


def add_app(tmp_path, name, text):
  (tmp_path / "apps" / f"{name}.toml").write_text(text)
  server.reload()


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
  token = db.new_admin_link()
  assert client.get(f"/admin/enter?token={token}").status_code == 303
  return client
