import asyncio
import time

import metrics as metrics_module
from starlette.testclient import TestClient
from test_visitor import MEALIE_HOST, forward_auth, post_password, setup_mealie


def row(app="net.klso.mealie", cls="2xx", client="10.0.0.9", count=1, host=""):
  host = host or ("mealie.example.com" if app else "nowhere.example.com")
  return {"client": client, "host": host, "app": app, "class": cls, "count": count}


def test_metrics_text_counts_requests_and_sign_ins(gateway, admin, visitor):
  setup_mealie(gateway)
  gateway.metrics.count(
    [row(), row(cls="3xx"), row(cls="5xx"), row(app="", cls="4xx")], time.time()
  )
  admin.post("/admin/sign-in", data={"password": "wrong"})
  start = forward_auth(visitor, MEALIE_HOST)
  for _ in range(4):
    post_password(visitor, start, "wrong")

  got = TestClient(gateway.metrics_app).get("/metrics")
  assert got.headers["content-type"].startswith("text/plain")
  lines = got.text.splitlines()
  assert (
    got.text.endswith("\n")
    and len(lines) == 4 + 2 * 4 + 2 * 3 + 6 + 2 + 1 + 3 + 2 + 2 + 17
  )
  assert "# TYPE gw_relay_connections gauge" in lines
  assert 'gw_relay_bytes_total{direction="out"} 0' in lines
  assert 'gw_requests_total{app="-",class="4xx"} 1' in lines
  assert 'gw_requests_total{app="-",class="2xx"} 0' in lines
  assert 'gw_requests_total{app="mealie",class="2xx"} 1' in lines
  assert 'gw_requests_total{app="mealie",class="3xx"} 1' in lines
  assert 'gw_requests_total{app="mealie",class="4xx"} 0' in lines
  assert 'gw_requests_total{app="mealie",class="5xx"} 1' in lines
  assert 'gw_sign_in_attempts_total{kind="admin",outcome="ok"} 1' in lines
  assert 'gw_sign_in_attempts_total{kind="admin",outcome="wrong"} 1' in lines
  assert 'gw_sign_in_attempts_total{kind="domain_account",outcome="refused"} 1' in lines
  assert 'gw_sign_in_attempts_total{kind="domain_account",outcome="wrong"} 3' in lines
  assert 'gw_sign_in_attempts_total{kind="domain_account",outcome="ok"} 0' in lines
  assert 'gw_throttled_total{app="mealie"} 0' in lines
  assert 'gw_throttled_total{app="admin"} 0' in lines
  assert 'gw_throttled_total{app="domain sign-in"} 1' in lines
  assert "gw_lockouts_total 1" in lines and "gw_lockdowns_total 0" in lines
  assert "gw_visitor_sessions 0" in lines
  assert TestClient(gateway.metrics_app).get("/admin/status").status_code == 404


def test_attempts_and_traffic_are_written_and_trimmed_at_30_days(gateway, admin):
  store = gateway.store
  admin.post("/admin/sign-in", data={"password": "wrong"})
  rows = store.q("SELECT kind, address, app, name, outcome FROM sign_in_attempts")
  assert [tuple(r) for r in rows] == [
    ("admin", "testclient", None, None, "ok"),
    ("admin", "testclient", None, None, "wrong"),
  ]

  now = time.time()
  m = gateway.metrics
  m.count([row(count=2), row(cls="5xx"), row(client="10.0.0.7"), row(client="")], now)
  asyncio.run(m.flush(now))
  m.count([row()], now)
  asyncio.run(m.flush(now))
  assert m.traffic == {}
  hour = int(now) // 3600 * 3600
  traffic = store.q("SELECT hour, address, host, requests, errors FROM traffic")
  assert sorted(tuple(r) for r in traffic) == [
    (hour, "10.0.0.7", "mealie.example.com", 1, 0),
    (hour, "10.0.0.9", "mealie.example.com", 4, 1),
  ]

  old = now - 31 * 86400
  store.q("UPDATE sign_in_attempts SET t = ? WHERE outcome = 'wrong'", int(old))
  store.q("UPDATE traffic SET hour = ? WHERE address = '10.0.0.7'", int(old))
  asyncio.run(m.flush(now))
  assert [r["outcome"] for r in store.q("SELECT * FROM sign_in_attempts")] == ["ok"]
  assert [r["address"] for r in store.q("SELECT * FROM traffic")] == ["10.0.0.9"]


HISTORY = {
  "since": 1000,
  "until": 1000 + 86400,
  "step": 300,
  "metrics": {
    'app/net.klso.kelso-gw/gw_requests_total{app="mealie",class="2xx"}': [
      {"t": 1000, "v": 1.0},
      {"t": 1300, "v": 2.0},
    ],
    'app/net.klso.kelso-gw/gw_requests_total{app="-",class="4xx"}': [
      {"t": 1300, "v": 2.0},
    ],
    "app/net.klso.kelso-gw/gw_lockouts_total": [{"t": 1000, "v": 9.0}],
    'app/net.klso.kelso-gw/gw_throttled_total{app="mealie"}': [
      {"t": 1000, "v": 0.0},
      {"t": 1300, "v": 0.5},
    ],
    'app/net.klso.kelso-gw/gw_throttled_total{app="wiki"}': [
      {"t": 1000, "v": 0.0},
      {"t": 1300, "v": 0.0},
    ],
  },
  "latest": {},
}


def test_live_page_with_and_without_kelsod_history(gateway, admin, visitor):
  setup_mealie(gateway)
  gateway.metrics.count([row(cls="5xx")], time.time())
  asyncio.run(gateway.metrics.flush(time.time()))
  post_password(visitor, forward_auth(visitor, MEALIE_HOST), "wrong")

  page = admin.get("/admin/status").text
  live = admin.get("/admin/live").text
  assert "History needs kelsod." in live and "History" not in page
  assert "10.0.0.9" in live and "100.0%" in page
  assert "Auth Log" in page and "Failed" in page
  assert "domain account" in page and "mealie" in page

  gateway.metrics._app_id = "net.klso.kelso-gw"
  gateway.metrics.fetch = lambda hours: HISTORY
  live = admin.get("/admin/live").text
  assert "History needs kelsod." not in live
  # Stacked: mealie's band sits on the unrouted requests' one.
  assert '<polygon class="s0" points="0.0,100.0 3.5,50.0 3.5,100.0 0.0,100.0"/>' in live
  assert '<polygon class="s1" points="0.0,75.0 3.5,0.0 3.5,50.0 0.0,100.0"/>' in live
  assert 'data-since="1000" data-until="87400"' in live
  assert "peak 4" in live
  assert "Throttled a second" in live and "peak 0.5" in live
  assert '<polygon class="s0" points="0.0,100.0 3.5,0.0 3.5,100.0 0.0,100.0"/>' in live
  assert '<span class="s1">mealie</span>' in live and ">wiki<" not in live

  gateway.metrics.fetch = lambda hours: {**HISTORY, "metrics": {}}
  assert "None throttled" in admin.get("/admin/live").text


def test_live_graphs_cover_a_day_a_week_or_a_month(gateway, admin):
  asked = []
  flood = 'app/net.klso.kelso-gw/gw_requests_total{app="mealie",class="2xx"}'

  def fetch(hours):
    asked.append(hours)
    points = [{"t": 1000, "v": 1.0, "max": 1.0}, {"t": 87400, "v": 1.0, "max": 8.0}]
    return {**HISTORY, "metrics": {flood: points}}

  gateway.metrics._app_id = "net.klso.kelso-gw"
  gateway.metrics.fetch = fetch
  day = admin.get("/admin/live").text
  assert '<a href="/admin/live" aria-current="page">Day</a>' in day
  assert "<span>24 hours ago</span>" in day and "The last 24 hours, by app" in day
  month = admin.get("/admin/live?span=month").text
  assert '<a href="/admin/live?span=month" aria-current="page">Month</a>' in month
  assert "<span>30 days ago</span>" in month and "The last 30 days, by app" in month
  assert "Most requests, last 24 hours" in month
  # A day's mean would hide the flood.
  assert "peak 8" in month
  assert asked == [24, 720]
  assert admin.get("/admin/live?span=year").status_code == 422
  denied = admin.get("/admin/live?show=denied&span=week").text
  assert '<a href="/admin/live?show=denied">Day</a>' in denied
  assert 'href="/admin/live?span=month&amp;show=denied">Month</a>' in denied


def test_a_graph_with_one_early_point_runs_to_now():
  # kelsod's first daily bucket starts before `since`.
  early = {"mealie": {900: 2.0}}
  stacked = metrics_module._graph_stacked("Requests", early, 1000, 2000)
  assert stacked.series == [("mealie", "0.0,0.0 1000.0,0.0 1000.0,100.0 0.0,100.0")]
  lines = metrics_module._graph_lines("Relay", {"open": [(900, 2.0)]}, 1000, 2000)
  assert lines.series == [("open, peak 2", "0.0,0.0 1000.0,0.0")]


def test_a_failed_traffic_write_keeps_the_counts(gateway, monkeypatch):
  import asyncio

  m = gateway.metrics
  m.count([row()], time.time())
  pending = dict(m.traffic)

  def full_disk(counts, now):
    raise OSError("disk full")

  monkeypatch.setattr(gateway.store, "record_traffic", full_disk)
  asyncio.run(m.flush(time.time()))
  assert m.traffic == pending


def test_status_minute_and_latest_auth_results(gateway, admin):
  m = gateway.metrics
  now = time.time()
  m.count([row(count=900)], now - 61)
  m.count([row(count=59), row(cls="5xx")], now)
  m.throttle("mealie")
  assert m.minute(now) == (60, 1, 1)
  assert m.minute(now + 61) == (0, 0, 0)
  for i in range(25):
    m.attempt("admin", "wrong", f"192.0.2.{i}")
  m.attempt("domain_account", "ok", "192.0.2.30", name="alice")
  m.attempt("admin", "refused", "192.0.2.31")
  page = admin.get("/admin/status/now").text
  assert page.count(">Failed</span>") == 18
  assert "Success" in page and "alice" in page and ">Throttled</span>" in page
  assert "192.0.2.0<" not in page


def test_relay_history_survives_a_missed_poll(gateway, fake_frontend):
  fake_frontend.relay = {"active": 7}
  asyncio.run(gateway.sync_frontend())
  fake_frontend.down = True
  asyncio.run(gateway.sync_frontend())
  assert "gw_relay_connections 7\n" in gateway.metrics.text()
  fake_frontend.down = False
  fake_frontend.relay = None
  asyncio.run(gateway.sync_frontend())
  assert "gw_relay_connections 0\n" in gateway.metrics.text()


def test_app_login_results_share_the_auth_log(gateway, admin, fake_frontend):
  # Well before the admin fixture signed in, which is the newest entry.
  now = int(time.time()) - 60
  fake_frontend.rows = [row(count=5)]
  fake_frontend.logins = [
    dict(
      time=now - 5 + i,
      source="edge",
      client="192.0.2.9",
      app="net.klso.jellyfin@dev1",
      host="admin-jellyfin.example.com",
      status=status,
      to_app=sent,
    )
    for i, (status, sent) in enumerate(
      [(401, False), (401, True), (429, False), (502, True), (200, True)]
    )
  ]
  asyncio.run(gateway.sync_frontend())
  log = gateway.metrics.auth_log()
  assert [a["outcome"] for a in log] == [
    "ok",
    "ok",
    "error",
    "refused",
    "wrong",
    "blocked",
  ]
  assert log[0]["kind"] == "admin"
  page = admin.get("/admin/status/now").text
  assert page.count("App login") == 5
  assert page.count("via edge") == 5
  assert page.count("admin-jellyfin.example.com") == 5
  assert "Gateway blocked" in page and "Accepted" in page and "Failed" in page
  assert "192.0.2.9" in page and "jellyfin@dev1" in page and ">502<" in page
  saved = [r for r in gateway.store.recent_sign_ins() if r["kind"] == "app"]
  assert [(r["t"], r["http_status"]) for r in saved] == [
    (now - 1, 200),
    (now - 2, 502),
    (now - 4, 401),
  ]
  assert all(
    r["name"] is None and r["host"] == "admin-jellyfin.example.com" for r in saved
  )


def test_login_burst_uses_one_transaction_and_keeps_newest_twenty(gateway):
  sql = []
  store = gateway.store
  store._conn.set_trace_callback(sql.append)
  try:
    gateway.metrics.app_logins(
      [
        dict(time=123, client=str(i), app="a", to_app=True, status=401)
        for i in range(1000)
      ]
    )
  finally:
    store._conn.set_trace_callback(None)
  assert sql.count("COMMIT") == 1
  assert [r["address"] for r in gateway.metrics.auth_log()] == [
    str(i) for i in range(999, 979, -1)
  ]
  assert gateway.metrics.attempts["app", "wrong"] == 1000


def test_refusal_rates_are_on_live_only(gateway, admin, fake_frontend):
  key = "app/net.klso.kelso-gw/"
  gateway.metrics.fetch = lambda hours: {
    **HISTORY,
    "metrics": {
      key + "gw_blocked_total": [{"t": 1000, "v": 0.01}, {"t": 1300, "v": 0.02}],
      key + 'gw_relay_refused_total{reason="address-limit"}': [{"t": 1000, "v": 0.1}],
      key + 'gw_relay_refused_total{reason="full"}': [{"t": 1300, "v": 0.0}],
    },
  }
  gateway.metrics._app_id = "net.klso.kelso-gw"
  gateway.store.settings["relay_address"] = "192.0.2.1:4443"
  fake_frontend.relay = {
    "address": "192.0.2.1:4443",
    "connected": True,
    "names": [],
    "closed": {"full": 500},
  }
  fake_frontend.rules = [{"id": "r-1", "hits": 4, "last": None}]
  asyncio.run(gateway.sync_frontend())
  # The running total is the frontend's own, not a sum that falls when a rule goes.
  assert "gw_blocked_total 4\n" in gateway.metrics.text()
  for path in ("/admin/status", "/admin/status/now"):
    page = admin.get(path).text
    assert "All Traffic" in page and "Turned away" not in page
    assert "Local and internet · Last minute" in page
  live = admin.get("/admin/live").text
  assert "turned away /s" in live and "blocked /s" in live
