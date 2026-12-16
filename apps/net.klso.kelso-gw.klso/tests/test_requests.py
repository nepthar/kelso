import time

import pytest


def recent(n, path, origin="lan", via="direct"):
  return {
    "id": n,
    "time": "2026-12-15T10:00:00Z",
    "client": "10.0.0.9",
    "origin": origin,
    "via": via,
    "host": "a.example.com",
    "app": "net.klso.a",
    "method": "GET",
    "path": path,
    "query_names": ["code"],
    "status": 200,
    "ms": 2.4,
    "bytes": 10,
    "user_agent": "curl/8",
  }


def test_status_shows_new_requests_from_the_frontend(gateway, admin, fake_frontend):
  def poll(after=""):
    found = admin.get("/admin/status/requests", params={"after": after}).json()
    return [r["path"] for r in found["rows"]], found["next"]

  assert poll() == ([], "first:0")

  fake_frontend.requests = [recent(1, "/recipes"), recent(2, "/late")]
  first = admin.get("/admin/status/requests").json()
  assert first["next"] == "first:2"
  assert first["rows"][0] == {
    "time": "2026-12-15T10:00:00Z",
    "address": "10.0.0.9",
    "from": "LAN",
    "host": "a.example.com",
    "method": "GET",
    "path": "/recipes",
    "status": 200,
    "ms": 2,
  }

  fake_frontend.requests.append(recent(3, "/next"))
  assert poll("first:2") == (["/next"], "first:3")
  assert poll("first:3") == ([], "first:3")

  # A restarted frontend with nothing yet must not keep the old cursor.
  fake_frontend.restart()
  fake_frontend.requests = []
  assert poll("first:3") == ([], "second:0")
  fake_frontend.requests = [recent(1, "/again")]
  assert poll("second:0") == (["/again"], "second:1")
  # A second tab still on the old instance gets everything once.
  assert poll("first:3") == (["/again"], "second:1")

  fake_frontend.down = True
  down = admin.get("/admin/status/requests?after=first:3")
  assert down.status_code == 502 and "did not answer" in down.json()["error"]


def test_asking_for_requests_is_not_the_admin_using_the_page(gateway, admin):
  before = time.time() - 100
  gateway.store.q("UPDATE admin_sessions SET last_seen = ?", before)
  assert admin.get("/admin/status/requests").status_code == 200
  assert (
    gateway.store.one("SELECT last_seen FROM admin_sessions")["last_seen"] == before
  )
  assert admin.get("/admin/status/requests?after=5").status_code == 422

  admin.post("/admin/sign-out")
  signed_out = admin.get("/admin/status/requests", follow_redirects=False)
  assert signed_out.status_code == 401 and signed_out.json() == {"error": "Signed out"}


@pytest.mark.parametrize(
  "origin, via, shown",
  [
    ("lan", "direct", "LAN"),
    ("internet", "direct", "internet, direct"),
    ("internet", "relay", "internet, relay"),
    ("internet", "web", "internet, web gateway"),
  ],
)
def test_a_request_says_where_it_came_from(
  gateway, admin, fake_frontend, origin, via, shown
):
  fake_frontend.requests = [recent(1, "/", origin, via)]
  [row] = admin.get("/admin/status/requests").json()["rows"]
  assert row["from"] == shown
