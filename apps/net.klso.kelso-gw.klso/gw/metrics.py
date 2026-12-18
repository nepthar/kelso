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
# A stacked graph has `series` instead: (name, band) for each that was ever
# above zero, the bands adding up to one shared peak.
# Why the relay refuses a connection: each is published from 0.
REFUSALS = ("full", "address-limit", "unknown-name", "no-hostname", "busy", "closed", "stalled")


class Graph(NamedTuple):
  title: str
  line: str
  peak: float
  series: list[tuple[str, str]] | None = None
  stacked: bool = False


class History(NamedTuple):
  since: int
  until: int
  graphs: list[Graph]
  relay: Graph | None = None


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
    # The relay's part of the frontend's status, and all rules' hits, as last read.
    self.relay: dict = {}
    self.day: tuple[int, dict[str, int]] | None = None
    self.blocked = 0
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

  def sample_relay(self, now, relay, blocked=0):
    self.relay, self.blocked = relay or {}, blocked
    if not relay or "active" not in relay:
      self._connections.clear()
      return
    point = (int(now), relay["active"])
    if self._connections and self._connections[-1][0] == point[0]:
      self._connections.pop()
    self._connections.append(point)

  def read_day(self) -> None:
    """Sets `day`: requests rules blocked and connections the relay refused, by
    reason, in the last 24 hours as kelso collected them. None without kelso's
    history. This waits on kelsod, so never call it on the event loop."""
    try:
      reply = self.fetch()
      prefix, step = f"app/{self._app_id}/", reply["step"]
      by = _by_label(reply["metrics"], prefix, "gw_relay_refused_total", "reason")
      blocked = _sum(reply["metrics"], prefix, "gw_blocked_total")
      # kelso keeps a rate for each step: the count is its sum over them.
      self.day = (
        round(sum(v for _, v in blocked) * step),
        {reason: round(sum(b.values()) * step) for reason, b in by.items()},
      )
    except Exception as e:
      log.info("no history from kelsod: %s", e)
      self.day = None

  def relay_graph(self, now):
    points = [(t, n) for t, n in self._connections if t >= now - 300]
    return _graph("Connections open", points, now - 300, now)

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

  @staticmethod
  def _app_login(login):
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
    return dict(
      kind="app",
      outcome=outcome,
      address=login["client"],
      app=login["app"],
      host=login.get("host"),
      name=None,
      t=login["time"],
      http_status=status,
    )

  def app_logins(self, logins):
    self._record([self._app_login(login) for login in logins])

  def attempt(self, kind, outcome, address, app=None, name=None) -> None:
    self._record(
      [
        dict(
          t=int(time.time()),
          kind=kind,
          address=address,
          app=app,
          name=name,
          outcome=outcome,
          http_status=None,
          host=None,
        )
      ]
    )

  def _record(self, rows):
    log = self.auth_log()
    # A blocked or throttled client can flood these, so keep them in memory only.
    saved = [r for r in rows if r["outcome"] not in ("refused", "blocked")]
    if saved:
      with self._store._tx():
        for row in saved:
          self._store.add_sign_in_attempt(**row)
    self.attempts.update((r["kind"], r["outcome"]) for r in rows)
    # Newest first within the same second, like recent_sign_ins in SQLite.
    log[:0] = reversed(rows)
    log.sort(key=lambda r: r["t"], reverse=True)
    del log[20:]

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
      await asyncio.to_thread(self.read_day)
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
    r = self.relay
    refused = {k: 0 for k in REFUSALS} | (r.get("closed") or {})
    out += [
      # kelso reads every few minutes: the most open at once since, not the
      # number at that instant.
      "# TYPE gw_relay_connections gauge",
      f"gw_relay_connections {max((n for _, n in self._connections), default=0)}",
      "# TYPE gw_relay_addresses gauge",
      f"gw_relay_addresses {r.get('addresses', 0)}",
      "# TYPE gw_relay_refused_total counter",
      *(f'gw_relay_refused_total{{reason="{_label(k)}"}} {n}' for k, n in refused.items()),
      "# TYPE gw_relay_bytes_total counter",
      f'gw_relay_bytes_total{{direction="in"}} {r.get("bytes_in", 0)}',
      f'gw_relay_bytes_total{{direction="out"}} {r.get("bytes_out", 0)}',
      # Every request and relayed connection a rule turned away.
      "# TYPE gw_blocked_total counter",
      f"gw_blocked_total {self.blocked}",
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
      def by_label(name, label):
        found = _by_label(metrics, prefix, name, label)
        # A kind is a word such as domain_account; an app's name is shown as it is.
        return {k.replace("_", " "): b for k, b in found.items()} if label == "kind" else found

      graphs = [
        _graph_stacked(title, by_label(name, label), since, until)
        for title, name, label in (
          ("Requests a second", "gw_requests_total", "app"),
          # Sign-in attempts are not counted by app: by what was signed in to.
          ("Sign-in attempts a second", "gw_sign_in_attempts_total", "kind"),
          ("Throttled a second", "gw_throttled_total", "app"),
        )
      ]
      by = _by_label(metrics, prefix, "gw_relay_bytes_total", "direction")
      relay = _graph_lines(
        "From the internet, through the relay",
        {
          "connections open": _sum(metrics, prefix, "gw_relay_connections"),
          "addresses": _sum(metrics, prefix, "gw_relay_addresses"),
          "turned away /s": _sum(metrics, prefix, "gw_relay_refused_total"),
          "blocked /s": _sum(metrics, prefix, "gw_blocked_total"),
          "bytes in /s": sorted(by.get("in", {}).items()),
          "bytes out /s": sorted(by.get("out", {}).items()),
        },
        since,
        until,
      )
      return History(since, until, graphs, relay)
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


def _by_label(metrics: dict, prefix: str, name: str, label: str) -> dict[str, dict]:
  found: dict[str, dict[int, float]] = {}
  for key, points in metrics.items():
    series, _, labels = key.removeprefix(prefix).partition("{")
    if series != name or not (value := re.search(label + r'="([^"]*)"', labels)):
      continue
    buckets = found.setdefault(value[1], {})
    for p in points:
      buckets[p["t"]] = buckets.get(p["t"], 0.0) + p["v"]
  return found


# One filled band for each series that was ever above zero, each on top of the
# ones before it, so the top edge is the total.
def _graph_stacked(title, by: dict[str, dict], since, until) -> Graph:
  shown = {name: b for name, b in sorted(by.items()) if any(b.values())}
  times = sorted({t for b in shown.values() for t in b})
  if len(times) < 2:
    return Graph(title, "", 0.0, series=[], stacked=True)
  peak = max(sum(b.get(t, 0.0) for b in shown.values()) for t in times)
  floor = [0.0] * len(times)
  series = []
  for name, b in shown.items():
    top = [low + b.get(t, 0.0) for low, t in zip(floor, times)]
    up = _line(list(zip(times, top)), peak, since, until)
    down = _line(list(zip(times, floor))[::-1], peak, since, until)
    series.append((name, f"{up} {down}"))
    floor = top
  return Graph(title, "", peak, series=series, stacked=True)


def _short(v: float) -> str:
  for unit in ("", "k", "M", "G"):
    if v < 1000 or unit == "G":
      break
    v /= 1000
  return f"{v:.3g}{unit}"


# Unlike things on one plot: each line is drawn against its own peak, which
# its name gives.
def _graph_lines(title, by: dict[str, list], since, until) -> Graph:
  series = [
    (f"{name}, peak {_short(peak)}", _line(points, peak, since, until))
    for name, points in by.items()
    if len(points) > 1 and (peak := max(v for _, v in points))
  ]
  return Graph(title, "", 0.0, series=series)


def _line(points, peak, since, until) -> str:
  span = max(until - since, 1)

  def xy(t, v):
    x = (t - since) / span * GRAPH_WIDTH
    y = GRAPH_HEIGHT - (v / peak * GRAPH_HEIGHT if peak else 0)
    return f"{x:.1f},{y:.1f}"

  return " ".join(xy(t, v) for t, v in points)


def _graph(title, points, since, until) -> Graph:
  peak = max((v for _, v in points), default=0.0)
  return Graph(title, _line(points, peak, since, until) if len(points) > 1 else "", peak)


def build_metrics(gw) -> FastAPI:
  app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

  @app.get("/metrics")
  async def metrics():
    return PlainTextResponse(
      gw.metrics.text(), media_type="text/plain; version=0.0.4; charset=utf-8"
    )

  return app
