import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "ctl"))
sys.path.insert(0, str(Path(__file__).parent))

import db  # noqa: E402
from fake_fe import FakeFe  # noqa: E402
from server import Config, Controller  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

ADMIN_PASSWORD = "correct horse battery"


@pytest.fixture
def fake():
  return FakeFe()


@pytest.fixture
def ctl(tmp_path, fake):
  db.migrate(tmp_path / "controller.db")
  c = Controller(
    Config(data_dir=tmp_path, admin_password=ADMIN_PASSWORD),
    fe_transport=fake.transport(),
  )
  yield c
  c.close()


def client(ctl):
  return TestClient(
    ctl.admin,
    base_url="https://fe.test",
    follow_redirects=False,
    headers={"origin": "https://fe.test"},
  )


@pytest.fixture
def admin(ctl):
  c = client(ctl)
  assert c.post("/sign-in", data={"password": ADMIN_PASSWORD}).status_code == 303
  return c


def run(coro):
  return asyncio.run(coro)
