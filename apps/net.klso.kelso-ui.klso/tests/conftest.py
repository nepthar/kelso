import os
import sys
import tempfile
from pathlib import Path

import pytest
from fakekelsod import FakeKelsod

ORIGIN = "https://kelso.test"
PASSWORD = "correct horse"

_fake = FakeKelsod().start()
os.environ["KELSO_API"] = _fake.address
os.environ["ADMIN_PASSWORD"] = PASSWORD
os.environ.pop("KELSO_UI_NO_AUTH", None)
SETTINGS = Path(tempfile.mkdtemp()) / "settings.json"
os.environ["KELSO_UI_SETTINGS"] = str(SETTINGS)
sys.path.append(str(Path(__file__).resolve().parents[3] / "shared-ui"))
sys.path.insert(0, str(Path(__file__).parent.parent / "ui"))

import frontdoor  # noqa: E402
import server  # noqa: E402
import web  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


@pytest.fixture
def fake():
  web._hostname = ""
  _fake.posts.clear()
  _fake.gets.clear()
  _fake.fail = None
  _fake.api = web.NEEDS_API
  yield _fake
  _fake.fail = None
  _fake.api = web.NEEDS_API


@pytest.fixture(autouse=True)
def fresh_settings():
  SETTINGS.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def fresh_buckets():
  for bucket in (frontdoor.general, frontdoor.signin):
    bucket.count = 0
    bucket.reset_at = 0.0


def _client():
  return TestClient(
    server.app,
    base_url=ORIGIN,
    follow_redirects=False,
    headers={"accept": "text/html", "origin": ORIGIN},
  )


@pytest.fixture
def anon():
  with _client() as client:
    yield client


@pytest.fixture
def client():
  with _client() as c:
    response = c.post("/login", data={"password": PASSWORD, "next": "/"})
    assert response.status_code == 303
    frontdoor.general.count = 0
    yield c
