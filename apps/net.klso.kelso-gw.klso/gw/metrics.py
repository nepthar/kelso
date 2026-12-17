import asyncio
import json
import logging
import re
import time
from collections import Counter, deque
from typing import NamedTuple
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

import apps

log = logging.getLogger("kelso.gw")
HOUR = 3600
FLUSH_SECONDS = 60
GRAPH_WIDTH, GRAPH_HEIGHT = 1000, 100
CLASSES = ("2xx", "3xx", "4xx", "5xx")
KINDS = ("admin", "domain_account", "app")
OUTCOMES = ("ok", "refused", "wrong")
# Throttled sign-ins that belong to no app.
ADMIN, DOMAIN_SIGN_IN = "admin", "domain sign-in"


def _label(value: str) -> str:
  return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class Minute(NamedTuple):
  requests: int
  errors: int
  throttled: int


# Under two readings there is no `line`; `only` holds the one reading, if any.
# A graph by app has `series` instead: (app, line) for each app that was ever
# above zero, against one shared peak.
class Graph(NamedTuple):
  title: str
  line: str
  peak: float
  only: float | None = None
  series: list[tuple[str, str]] | None = None


class History(NamedTuple):
  since: int
  until: int
  graphs: list[Graph]


class Metrics:
  def __init__(self, store, routes, *, socket_path: str = "", app_id: str = ""):
    self._store = store
    self._routes = routes
    self._socket = socket_path
    self._app_id = app_id
    self.requests: Counter = Counter()
    self.attempts: Counter = Counter()
    self.throttled: Counter = Counter()
    self.lockouts = 0
    self.lockdowns = 0
    self._seconds: deque = deque(maxlen=60)
    self._connections: deque = deque(maxlen=301)
    self._auth_log: list | None = None
    self.traffic: dict[tuple[int, str, str], list[int]] = {}
    self.fetch = self._ask_kelsod

  def _bucket(self, now):
    second = int(now)
    if not self._seconds or self._seconds[-1][0] != second:
      self._seconds.append((second, Counter()))
    return self._seconds[-1][1]

  def minute(self, now):
    totals = Counter()
    for second, counts in self._seconds:
      if second > int(now) - 60:
        totals.update(counts)
    return Minute(totals["requests"], totals["errors"], totals["throttled"])

  def sample_relay(self, now, relay):
    if not relay or "active" not in relay:
      self._connections.clear()
      return
    point = (int(now), relay["active"])
    if self._connections and self._connections[-1][0] == point[0]:
      self._connections.pop()
    self._connections.append(point)

  def relay_graph(self, now):
    points = [(t, n) for t, n in self._connections if t >= now - 300]
    return _graph("Relay connections", points, now - 300, now)

  # Rows the frontend drained: counts by client, host, app and status class.
  def count(self, rows: list[dict], now: float) -> None:
    hour = int(now) // HOUR * HOUR
    bucket = self._bucket(now)
    for row in rows:
      n, cls = row["count"], row["class"]
      bucket["requests"] += n
      if cls == "5xx":
        bucket["errors"] += n
      app = apps.app_name(row["app"]) if row["app"] else "-"
      self.requests[(app, cls if cls in CLASSES else "2xx")] += n
      counts = self.traffic.setdefault((hour, row["client"], row["host"]), [0, 0])
      counts[0] += n
      counts[1] += n if cls == "5xx" else 0

  def app_login(self, login):
    status = login["status"]
    if status == 429:
      outcome = "refused"
    elif status >= 500:
      outcome = "error"
    elif not login["to_app"]:
      outcome = "blocked"
    elif 200 <= status < 300:
      outcome = "ok"
    elif 300 <= status < 400:
      outcome = "redirect"
    else:
      outcome = "wrong"
    self.attempt(
      "app", outcome, login["client"], login["app"], t=login["time"], http_status=status
    )

  def attempt(
    self, kind, outcome, address, app=None, name=None, *, t=None, http_status=None
  ) -> None:
    self.attempts[(kind, outcome)] += 1
    row = dict(
      t=int(time.time()) if t is None else t,
      kind=kind,
      address=address,
      app=app,
      name=name,
      outcome=outcome,
      http_status=http_status,
    )
    # App results arrive in batches after other sign-ins may have been recorded.
    log = self.auth_log()
    log.insert(0, row)
    log.sort(key=lambda r: r["t"], reverse=True)
    del log[20:]
    # A blocked or throttled client can flood these, so keep them in memory only.
    if outcome not in ("refused", "blocked"):
      self._store.add_sign_in_attempt(**row)

  def auth_log(self):
    if self._auth_log is None:
      self._auth_log = list(self._store.recent_sign_ins())
    return self._auth_log

  # Every 429 the gateway answers itself, by app name, ADMIN or DOMAIN_SIGN_IN.
  def throttle(self, app: str) -> None:
    self.throttled[app] += 1
    self._bucket(time.time())["throttled"] += 1

  def lockdown(self) -> None:
    self.lockdowns += 1

  def lockout(self) -> None:
    self.lockouts += 1

  async def flush(self, now: float) -> None:
    counts, self.traffic = self.traffic, {}
    try:
      await asyncio.to_thread(self._store.record_traffic, counts, now)
    except Exception:
      # Kept for the next flush: a full disk or locked database passes.
      log.exception("could not record traffic")
      for key, (requests, errors) in counts.items():
        pending = self.traffic.setdefault(key, [0, 0])
        pending[0] += requests
        pending[1] += errors

  async def run(self) -> None:
    while True:
      await asyncio.sleep(FLUSH_SECONDS)
      await self.flush(time.time())

  # Every series starts at 0: kelso reads a rate from two readings, so a series
  # first seen at 5 would lose the 5.
  def text(self) -> str:
    routed = {app.name for app in self._routes.loaded().values()}
    names = sorted(routed | {app for app, _ in self.requests} | {"-"})
    out = ["# TYPE gw_requests_total counter"]
    for app in names:
      for cls in CLASSES:
        n = self.requests[(app, cls)]
        out.append(f'gw_requests_total{{app="{_label(app)}",class="{cls}"}} {n}')
    out.append("# TYPE gw_sign_in_attempts_total counter")
    for kind in KINDS:
      outcomes = (
        OUTCOMES + ("blocked", "error", "redirect") if kind == "app" else OUTCOMES
      )
      for outcome in outcomes:
        n = self.attempts[(kind, outcome)]
        out.append(
          f'gw_sign_in_attempts_total{{kind="{kind}",outcome="{outcome}"}} {n}'
        )
    out.append("# TYPE gw_throttled_total counter")
    for app in sorted(routed | set(self.throttled) | {ADMIN, DOMAIN_SIGN_IN}):
      n = self.throttled[app]
      out.append(f'gw_throttled_total{{app="{_label(app)}"}} {n}')
    out += [
      "# TYPE gw_lockouts_total counter",
      f"gw_lockouts_total {self.lockouts}",
      "# TYPE gw_lockdowns_total counter",
      f"gw_lockdowns_total {self.lockdowns}",
      "# TYPE gw_visitor_sessions gauge",
      f"gw_visitor_sessions {self._store.live_visitor_session_count()}",
    ]
    return "\n".join(out) + "\n"

  def _ask_kelsod(self) -> dict:
    if not self._socket:
      raise RuntimeError("no metrics socket")
    conn = apps._UnixConnection(self._socket, timeout=3)
    prefix = quote(f"app/{self._app_id}/", safe="")
    try:
      conn.request("GET", f"/metrics?prefix={prefix}&hours=24")
      response = conn.getresponse()
      body = json.loads(response.read())
    finally:
      conn.close()
    if response.status >= 400:
      raise RuntimeError(f"kelsod answered {response.status}")
    return body

  def history(self) -> History | None:
    try:
      reply = self.fetch()
      prefix = f"app/{self._app_id}/"
      since, until = reply["since"], reply["until"]
      metrics = reply["metrics"]
      graphs = [
        _graph(title, _sum(metrics, prefix, name), since, until)
        for title, name in (
          ("Requests a second", "gw_requests_total"),
          ("Sign-in attempts a second", "gw_sign_in_attempts_total"),
        )
      ]
      by_app = _by_app(metrics, prefix, "gw_throttled_total")
      graphs.append(_graph_by("Throttled a second", by_app, since, until))
      return History(since, until, graphs)
    except Exception as e:
      log.info("no history from kelsod: %s", e)
      return None


def _sum(metrics: dict, prefix: str, name: str) -> list[tuple[int, float]]:
  buckets: dict[int, float] = {}
  for key, points in metrics.items():
    if key.removeprefix(prefix).partition("{")[0] != name:
      continue
    for point in points:
      buckets[point["t"]] = buckets.get(point["t"], 0.0) + point["v"]
  return sorted(buckets.items())


def _by_app(metrics: dict, prefix: str, name: str) -> dict[str, list]:
  found: dict[str, list] = {}
  for key, points in metrics.items():
    series, _, labels = key.removeprefix(prefix).partition("{")
    if series != name or not (app := re.search(r'app="([^"]*)"', labels)):
      continue
    found.setdefault(app[1], []).extend((p["t"], p["v"]) for p in points)
  return {app: sorted(points) for app, points in found.items()}


def _graph_by(title, by_app: dict[str, list], since, until) -> Graph:
  shown = {
    app: points
    for app, points in sorted(by_app.items())
    if len(points) > 1 and any(v for _, v in points)
  }
  peak = max((v for points in shown.values() for _, v in points), default=0.0)
  series = [(app, _line(points, peak, since, until)) for app, points in shown.items()]
  return Graph(title, "", peak, series=series)


def _line(points, peak, since, until) -> str:
  span = max(until - since, 1)

  def xy(t, v):
    x = (t - since) / span * GRAPH_WIDTH
    y = GRAPH_HEIGHT - (v / peak * GRAPH_HEIGHT if peak else 0)
    return f"{x:.1f},{y:.1f}"

  return " ".join(xy(t, v) for t, v in points)


def _graph(title, points, since, until) -> Graph:
  peak = max((v for _, v in points), default=0.0)
  if len(points) < 2:
    return Graph(title, "", peak, points[0][1] if points else None)
  return Graph(title, _line(points, peak, since, until), peak)


def build_metrics(gw) -> FastAPI:
  app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

  @app.get("/metrics")
  async def metrics():
    return PlainTextResponse(
      gw.metrics.text(), media_type="text/plain; version=0.0.4; charset=utf-8"
    )

  return app
