import asyncio
import json
import time

import metrics
from starlette.testclient import TestClient
from test_visitor import MEALIE_HOST, forward_auth, post_passcode, setup_mealie


def line(host="mealie.example.com", status=200, address="10.0.0.9", entry="websecure"):
  return json.dumps(
    {
      "entryPointName": entry,
      "RequestHost": host,
      "ClientHost": address,
      "DownstreamStatus": status,
    }
  )


def test_follower_reads_each_line_once_and_trims_a_long_log(tmp_path):
  log = tmp_path / "access.log"
  log.write_text("old\n")
  follower = metrics.AccessLog(log)
  assert follower.read() == []

  with log.open("a") as f:
    f.write("a\nb")
  assert follower.read() == [b"a"]
  with log.open("a") as f:
    f.write("c\nd\n")
  assert follower.read() == [b"bc", b"d"]
  assert follower.read() == []

  follower.max_bytes = 1
  with log.open("a") as f:
    f.write("e\nf\n")
  assert follower.read() == [b"e", b"f"]
  assert log.read_text() == "" and (tmp_path / "access.log.1").read_text().endswith(
    "f\n"
  )
  with log.open("a") as f:
    f.write("g\n")
  assert follower.read() == [b"g"]


def test_follower_reads_a_log_made_after_it_started_from_its_first_line(tmp_path):
  log = tmp_path / "access.log"
  follower = metrics.AccessLog(log)
  assert follower.read() == []
  log.write_text("a\n")
  assert follower.read() == [b"a"]


def test_metrics_text_counts_requests_and_sign_ins(gateway, admin, visitor):
  setup_mealie(gateway)
  m = gateway.metrics
  for text in (
    line(),
    line(status=302),
    line(status=503),
    line(host="nowhere.example.com", status=404),
    line(entry="admin"),
    "not json",
  ):
    m.take(text.encode(), time.time())
  admin.post("/admin/sign-in", data={"password": "wrong"})
  start = forward_auth(visitor, MEALIE_HOST)
  for _ in range(4):
    post_passcode(visitor, start, "000000")

  got = TestClient(gateway.metrics_app).get("/metrics")
  assert got.headers["content-type"].startswith("text/plain")
  lines = got.text.splitlines()
  assert got.text.endswith("\n") and len(lines) == 4 + 2 * 4 + 3 * 3 + 1 + 3 + 2 + 2
  assert 'gw_requests_total{app="-",class="4xx"} 1' in lines
  assert 'gw_requests_total{app="-",class="2xx"} 0' in lines
  assert 'gw_requests_total{app="mealie",class="2xx"} 1' in lines
  assert 'gw_requests_total{app="mealie",class="3xx"} 1' in lines
  assert 'gw_requests_total{app="mealie",class="4xx"} 0' in lines
  assert 'gw_requests_total{app="mealie",class="5xx"} 1' in lines
  assert 'gw_sign_in_attempts_total{kind="admin",outcome="ok"} 1' in lines
  assert 'gw_sign_in_attempts_total{kind="admin",outcome="wrong"} 1' in lines
  assert 'gw_sign_in_attempts_total{kind="passcode",outcome="refused"} 1' in lines
  assert 'gw_sign_in_attempts_total{kind="passcode",outcome="wrong"} 3' in lines
  assert 'gw_sign_in_attempts_total{kind="domain_account",outcome="ok"} 0' in lines
  assert 'gw_throttled_total{app="mealie"} 1' in lines
  assert 'gw_throttled_total{app="admin"} 0' in lines
  assert 'gw_throttled_total{app="domain sign-in"} 0' in lines
  assert "gw_lockouts_total 1" in lines and "gw_lockdowns_total 0" in lines
  assert "gw_visitor_sessions 0" in lines
  assert TestClient(gateway.metrics_app).get("/admin/status").status_code == 404


def test_attempts_and_traffic_are_written_and_trimmed_at_30_days(gateway, admin):
  store = gateway.store
  admin.post("/admin/sign-in", data={"password": "wrong"})
  rows = store.q("SELECT kind, address, app, account, outcome FROM sign_in_attempts")
  assert [tuple(r) for r in rows] == [
    ("admin", "testclient", None, None, "ok"),
    ("admin", "testclient", None, None, "wrong"),
  ]

  now = time.time()
  m = gateway.metrics
  for status in (200, 200, 502):
    m.take(line(status=status).encode(), now)
  m.take(line(address="10.0.0.7").encode(), now)
  asyncio.run(m.flush(now))
  m.take(line().encode(), now)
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


def test_status_page_with_and_without_kelsod_history(gateway, admin, visitor):
  setup_mealie(gateway)
  gateway.metrics.take(line(status=500).encode(), time.time())
  asyncio.run(gateway.metrics.flush(time.time()))
  post_passcode(visitor, forward_auth(visitor, MEALIE_HOST), "000000")

  page = admin.get("/admin/status").text
  assert "History needs kelsod." in page
  assert "10.0.0.9" in page and "100.0%" in page
  assert "passcode" in page and "mealie" in page

  gateway.metrics._app_id = "net.klso.kelso-gw"
  gateway.metrics.fetch = lambda: HISTORY
  page = admin.get("/admin/status").text
  assert "History needs kelsod." not in page
  assert 'points="0.0,75.0 3.5,0.0"' in page
  assert 'data-since="1000" data-until="87400"' in page
  assert "peak 4" in page
  assert "Throttled a second" in page and "peak 0.5" in page
  assert '<polyline class="s0" points="0.0,100.0 3.5,0.0"/>' in page
  assert '<span class="s0">mealie</span>' in page and ">wiki<" not in page

  gateway.metrics.fetch = lambda: {**HISTORY, "metrics": {}}
  assert "None throttled" in admin.get("/admin/status").text


def test_a_graph_with_one_reading_shows_its_number():
  from metrics import _graph

  assert _graph("Requests a second", [(50, 1.77)], 0, 100)[:4] == (
    "Requests a second",
    "",
    1.77,
    1.77,
  )
  assert _graph("Requests a second", [], 0, 100).only is None
  assert _graph("Requests a second", [(0, 1.0), (100, 2.0)], 0, 100).line


def test_a_failed_traffic_write_keeps_the_counts(gateway, monkeypatch):
  import asyncio

  m = gateway.metrics
  m.take(line().encode(), time.time())
  pending = dict(m.traffic)

  def full_disk(counts, now):
    raise OSError("disk full")

  monkeypatch.setattr(gateway.store, "record_traffic", full_disk)
  asyncio.run(m.flush(time.time()))
  assert m.traffic == pending
