import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from kelso.daemon.app_api import create_app_api
from kelso.jobs.metrics import HostMetricsJob
from kelso.lib import activity, scrape
from kelso.lib.config import load_config
from kelso.lib.kelso import KelsoCtx
from kelso.lib.scrape import parse_exposition, record_app_metrics

APP = "net.test.shop"
EXPOSITION = """\
# HELP requests_total Requests served.
# TYPE requests_total counter
requests_total{route="/b",class="2xx"} 10 1700000000000
requests_total{class="5xx", route="/a"} 3
# TYPE in_flight gauge
in_flight 4
# TYPE latency histogram
latency_bucket{le="1"} 2
latency_sum 1.5
untyped_thing 7
"""


@pytest.fixture
def ctx(kelso_env, monkeypatch):
  monkeypatch.setattr(scrape, "_counters_before", {})
  kelso_env.set_containers(
    [{"app_id": APP, "run_unit": "main", "id": "abc", "state": "running"}]
  )
  ctx = KelsoCtx(load_config())
  ctx.kelso_db.set_port(
    APP,
    "metrics",
    {
      "name": "metrics",
      "run_unit_name": "main",
      "host_port": 41001,
      "container_port": 9090,
      "proto": "tcp",
      "type": "prometheus",
    },
  )
  return ctx


def _serve(monkeypatch, *bodies, start=100.0):
  """Serve each body on one fetch, 300 seconds apart."""
  queue = list(bodies)
  times = iter(start + 300 * i for i in range(len(bodies)))
  urls = []

  def fetch(url):
    urls.append(url)
    return queue.pop(0)

  monkeypatch.setattr(scrape, "fetch_metrics", fetch)
  monkeypatch.setattr(scrape, "time", SimpleNamespace(monotonic=lambda: next(times)))
  return urls


def _gauges(ctx):
  return {k: float(e.value) for k, e in ctx.read_gauges("app/").items()}


def test_parse_keeps_counters_and_gauges_with_sorted_labels():
  assert parse_exposition(EXPOSITION) == [
    ('requests_total{class="2xx",route="/b"}', "counter", 10.0),
    ('requests_total{class="5xx",route="/a"}', "counter", 3.0),
    ("in_flight", "gauge", 4.0),
  ]


def test_parse_keeps_escaped_label_values():
  text = '# TYPE up gauge\nup{path="a\\"b,c"} 1\n'
  assert parse_exposition(text) == [('up{path="a\\"b,c"}', "gauge", 1.0)]


def test_a_counter_is_recorded_as_its_rate_from_the_second_fetch(ctx, monkeypatch):
  first = "# TYPE hits_total counter\nhits_total 100\n# TYPE temp gauge\ntemp 21\n"
  second = "# TYPE hits_total counter\nhits_total 400\n"
  urls = _serve(monkeypatch, first, second)

  assert record_app_metrics(ctx) == 1
  assert _gauges(ctx) == {f"gauge/app/{APP}/temp": 21.0}

  assert record_app_metrics(ctx) == 1
  assert _gauges(ctx)[f"gauge/app/{APP}/hits_total"] == 1.0
  assert urls == ["http://127.0.0.1:41001/metrics"] * 2


def test_a_counter_that_went_down_records_nothing(ctx, monkeypatch):
  counter = "# TYPE hits_total counter\nhits_total {}\n"
  _serve(monkeypatch, counter.format(500), counter.format(20), counter.format(320))

  assert record_app_metrics(ctx) == 0
  assert record_app_metrics(ctx) == 0
  assert record_app_metrics(ctx) == 1
  assert _gauges(ctx)[f"gauge/app/{APP}/hits_total"] == 1.0


def test_an_app_keeps_only_the_first_500_series(ctx, monkeypatch, caplog):
  lines = "".join(f'g{{n="{i:04}"}} {i}\n' for i in range(600))
  _serve(monkeypatch, "# TYPE g gauge\n" + lines)

  with caplog.at_level(logging.WARNING, "kelso.scrape"):
    assert record_app_metrics(ctx) == 500

  gauges = _gauges(ctx)
  assert f'gauge/app/{APP}/g{{n="0499"}}' in gauges
  assert f'gauge/app/{APP}/g{{n="0500"}}' not in gauges
  assert [r.getMessage() for r in caplog.records] == [
    f"{APP} sent 600 metric series; kept the first 500"
  ]


def test_an_app_that_does_not_answer_does_not_fail_the_job(ctx, monkeypatch, caplog):
  def refuse(url):
    raise ConnectionRefusedError("connection refused")

  monkeypatch.setattr(scrape, "fetch_metrics", refuse)
  monkeypatch.setattr("kelso.lib.metric.cpu_used_since_last", lambda: 0.4)
  monkeypatch.setattr("kelso.lib.metric.kelso_disks", lambda _ctx: [])

  with caplog.at_level(logging.WARNING, "kelso.scrape"):
    job = HostMetricsJob.call({}, ctx, started_by=activity.BY_KELSOD)

  assert job.state == "done"
  assert "could not read metrics from net.test.shop" in caplog.text
  assert _gauges(ctx) == {}


def test_the_app_socket_serves_only_metrics(ctx):
  ctx.record_gauge(f"app/{APP}/temp", 21)
  ctx.record_gauge("host_cpu_used_ratio", 0.4)
  client = TestClient(create_app_api(lambda: ctx))

  body = client.get("/metrics", params={"prefix": "app/", "hours": 2}).json()
  assert set(body["latest"]) == {f"app/{APP}/temp"}
  assert body["latest"][f"app/{APP}/temp"]["v"] == 21.0
  assert client.get("/metrics", params={"hours": 0}).status_code == 400
  assert client.get("/apps").status_code == 404
  assert client.get("/openapi.json").status_code == 404


def test_typed_ports_follow_what_is_loaded(ctx):
  from kelso.lib.typed_ports import TypedPort, ports_of

  assert ports_of("prometheus", ctx) == (TypedPort(APP, "metrics", 41001),)
  assert ports_of("postgres", ctx) == ()
  # Another process, such as the CLI, unloads the app.
  KelsoCtx(load_config()).kelso_db.clear_ports(APP)
  assert ports_of("prometheus", ctx) == ()


def test_a_redirect_is_refused_not_followed():
  import http.server
  import threading
  import urllib.error

  class Redirects(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
      self.send_response(302)
      self.send_header("Location", "http://127.0.0.1:1/elsewhere")
      self.end_headers()

    def log_message(self, *args):
      pass

  server = http.server.HTTPServer(("127.0.0.1", 0), Redirects)
  threading.Thread(target=server.handle_request, daemon=True).start()
  try:
    with pytest.raises(urllib.error.HTTPError) as refused:
      scrape.fetch_metrics(f"http://127.0.0.1:{server.server_port}/metrics")
    assert refused.value.code == 302
  finally:
    server.server_close()
