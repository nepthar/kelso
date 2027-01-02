import time

import pytest


def recent(path, origin="lan", via="direct", client="10.0.0.9", rule="", **more):
  return {
    "blockable": origin == "internet",
    "time": "2026-12-15T10:00:00Z",
    "client": client,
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
    "rule": rule,
  } | more


def test_live_shows_new_requests_from_the_frontend(gateway, admin, fake_frontend):
  def only(**params):
    return [
      r["path"] for r in admin.get("/admin/live/requests", params=params).json()["rows"]
    ]

  assert only() == []
  fake_frontend.host_bytes["home.example.com"] = 120
  sample = admin.get("/admin/live/requests").json()
  assert sample["routes"] == [
    {
      "app": "Sign-in host",
      "host": "home.example.com",
      "bytes": 120,
      "destination": "This gateway",
    }
  ]
  assert sample["elapsed_ms"] > 0

  fake_frontend.requests = [recent("/recipes"), recent("/late")]
  first = admin.get("/admin/live/requests").json()
  assert first["instance"] == "first"
  assert first["rows"][0] == {
    "time": "2026-12-15T10:00:00Z",
    "address": "10.0.0.9",
    "block": "10.0.0.9",
    "blockable": False,
    "from": "LAN",
    "host": "a.example.com",
    "method": "GET",
    "path": "/recipes",
    "status": 200,
    "ms": 2,
    "user_agent": "curl/8",
    "rule": "",
  }

  fake_frontend.requests.append(recent("/next", "internet", host="b.example.com"))

  assert only(**{"from": "internet"}) == ["/next"] == only(host="b.example.com")
  assert only(**{"from": "lan"}) == ["/recipes", "/late"] == only(host="a.example.com")
  assert only(host="a.example.com", **{"from": "internet"}) == []
  assert only() == ["/recipes", "/late", "/next"]
  fake_frontend.requests.extend(
    recent("/busy", host="b.example.com") for _ in range(101)
  )
  assert only() == ["/busy"] * 100
  assert only(host="a.example.com") == ["/recipes", "/late"]
  assert only(**{"from": "internet"}) == ["/next"]

  fake_frontend.restart()
  fake_frontend.requests = []
  assert only() == []
  fake_frontend.down = True
  down = admin.get("/admin/live/requests")
  assert down.status_code == 502 and "did not answer" in down.json()["error"]


@pytest.mark.parametrize(
  "show, paths",
  [("all", ["/in", "/out"]), ("allowed", ["/in"]), ("denied", ["/out"])],
)
def test_live_shows_all_allowed_or_denied(admin, api, fake_frontend, show, paths):
  fake_frontend.requests = [recent("/in"), recent("/out", status=401)]
  found = admin.get(f"/admin/live/requests?show={show}").json()
  assert [r["path"] for r in found["rows"]] == paths
  page = admin.get(f"/admin/live?show={show}").text
  assert f'<option value="{show}" selected>' in page
  assert admin.get("/admin/live?show=some").status_code == 422
  found = api.get(f"/api/requests?show={show}").json()
  assert [r["path"] for r in found["requests"]] == paths


def test_live_relay_refusal_has_no_http_response(admin, fake_frontend):
  fake_frontend.requests = [
    recent(
      "",
      "internet",
      "relay",
      method="",
      status=0,
      ms=0,
      blockable=False,
      refusal="unknown-name",
    )
  ]
  [row] = admin.get("/admin/live/requests?from=internet").json()["rows"]
  assert (row["from"], row["status"], row["ms"]) == (
    "internet, relay",
    "Unknown host",
    None,
  )
  assert not row["blockable"]


def test_blocking_an_ipv6_visitor_starts_from_its_64(admin, fake_frontend):
  client = "2600:100e:b03f:4298::b599"
  fake_frontend.requests = [recent("/", "internet", "relay", client)]
  [row] = admin.get("/admin/live/requests").json()["rows"]
  assert (row["address"], row["block"]) == (client, "2600:100e:b03f:4298::/64")


def test_asking_for_requests_is_not_the_admin_using_the_page(gateway, admin):
  before = time.time() - 100
  gateway.store.q("UPDATE admin_sessions SET last_seen = ?", before)
  assert admin.get("/admin/live/requests").status_code == 200
  assert (
    gateway.store.one("SELECT last_seen FROM admin_sessions")["last_seen"] == before
  )

  admin.post("/admin/sign-out")
  signed_out = admin.get("/admin/live/requests", follow_redirects=False)
  assert signed_out.status_code == 401 and signed_out.json() == {"error": "Signed out"}


@pytest.mark.parametrize(
  "origin, via, shown, more",
  [
    ("lan", "direct", "LAN", {}),
    ("internet", "direct", "internet, direct", {}),
    ("internet", "direct", "LAN or internet, direct", {"blockable": False}),
    ("internet", "relay", "internet, relay", {}),
    ("internet", "web", "internet, source edge", {"source": "edge"}),
    (
      "internet",
      "web",
      "peer for edge",
      {
        "source": "edge",
        "peer": "10.0.0.5",
        "client": "",
        "blockable": False,
        "refusal": "invalid-visitor",
      },
    ),
  ],
)
def test_a_request_says_where_it_came_from(
  gateway, admin, fake_frontend, origin, via, shown, more
):
  fake_frontend.requests = [recent("/", origin, via, **more)]
  [row] = admin.get("/admin/live/requests").json()["rows"]
  if more.get("refusal"):
    assert row["address"] == "10.0.0.5" and row["status"] == "Invalid visitor IP"
  assert (row["from"], row["blockable"]) == (
    shown,
    origin == "internet" and more.get("blockable", True),
  )
