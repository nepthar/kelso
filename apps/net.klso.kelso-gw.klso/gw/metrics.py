import asyncio
import json
import logging
import os
import re
import shutil
import time
from collections import Counter, deque
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

import apps

log = logging.getLogger("kelso.gw")
HOUR = 3600
DAY = 86400
ACCESS_LOG_BYTES = 32 * 1024 * 1024
ACCESS_LOG_KEEP = 3
FLUSH_SECONDS = 60
GRAPH_WIDTH, GRAPH_HEIGHT = 1000, 100
CLASSES = ("2xx", "3xx", "4xx", "5xx")
KINDS = ("admin", "domain_account", "passcode")
OUTCOMES = ("ok", "refused", "wrong")
# Throttled sign-ins that belong to no app.
ADMIN, DOMAIN_SIGN_IN = "admin", "domain sign-in"


# Parsed instead of using Traefik's metrics endpoint, which lacks client addresses.
class AccessLog:
  def __init__(self, path: Path, max_bytes: int = ACCESS_LOG_BYTES):
    self.path = path
    self.max_bytes = max_bytes
    self._file = None
    self._part = b""
    # The last start already counted what is logged so far.
    self._skip = True

  def read(self) -> list[bytes]:
    if self._file is None:
      try:
        self._file = self.path.open("rb")
      except OSError:
        # Not made yet: when Traefik makes it, all of it is new.
        self._skip = False
        return []
      if self._skip:
        self._file.seek(0, os.SEEK_END)
    *lines, self._part = (self._part + self._file.read()).split(b"\n")
    if rotate_access_log(self.path, max_bytes=self.max_bytes):
      self._file.seek(0)
      self._part = b""
    return lines


# Copy-then-truncate: Traefik holds the file open in another container and
# can't be signalled to reopen it.
def rotate_access_log(
  access_log: Path, *, max_bytes: int = ACCESS_LOG_BYTES, keep: int = ACCESS_LOG_KEEP
) -> bool:
  tmp = access_log.with_name(f".{access_log.name}.1.tmp")
  try:
    if access_log.stat().st_size <= max_bytes:
      return False
    if keep > 0:
      shutil.copyfile(access_log, tmp)
      for i in range(keep, 1, -1):
        older = access_log.with_name(f"{access_log.name}.{i - 1}")
        if older.exists():
          os.replace(older, access_log.with_name(f"{access_log.name}.{i}"))
      os.replace(tmp, access_log.with_name(f"{access_log.name}.1"))
    os.truncate(access_log, 0)
    return True
  except OSError:
    tmp.unlink(missing_ok=True)
    return False


def status_class(status) -> str:
  code = status if isinstance(status, int) else 0
  return f"{min(max(code // 100, 2), 5)}xx"


def _label(value: str) -> str:
  return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class Window(NamedTuple):
  label: str
  requests: int
  errors: int
  failed_sign_ins: int
  lockouts: int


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
    self._lockout_times: deque = deque()
    self.traffic: dict[tuple[int, str, str], list[int]] = {}
    self.fetch = self._ask_kelsod

  def take(self, line: bytes, now: float) -> None:
    try:
      entry = json.loads(line)
    except ValueError:
      return
    if not isinstance(entry, dict) or entry.get("entryPointName") == "admin":
      return
    host = str(entry.get("RequestHost", ""))
    status = entry.get("DownstreamStatus", 0)
    app = self._routes.by_host(host)
    self.requests[(app.name if app else "-", status_class(status))] += 1
    key = (int(now) // HOUR * HOUR, str(entry.get("ClientHost", "")), host)
    counts = self.traffic.setdefault(key, [0, 0])
    counts[0] += 1
    counts[1] += isinstance(status, int) and status >= 500

  def attempt(self, kind, outcome, address, app=None, account=None) -> None:
    self.attempts[(kind, outcome)] += 1
    # Refused attempts get no row: nothing limits how many a locked-out address sends.
    if outcome != "refused":
      self._store.add_sign_in_attempt(kind, address, app, account, outcome)

  # Every 429 the gateway answers itself, by app name, ADMIN or DOMAIN_SIGN_IN.
  def throttle(self, app: str) -> None:
    self.throttled[app] += 1

  def lockdown(self) -> None:
    self.lockdowns += 1

  def lockout(self) -> None:
    now = time.time()
    self.lockouts += 1
    self._lockout_times.append(now)
    while self._lockout_times[0] < now - DAY:
      self._lockout_times.popleft()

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

  async def run(self, access_log: Path) -> None:
    follower = AccessLog(access_log)
    flushed = time.time()
    while True:
      lines = await asyncio.to_thread(follower.read)
      now = time.time()
      for line in lines:
        self.take(line, now)
      if now - flushed >= FLUSH_SECONDS:
        await self.flush(now)
        flushed = now
      await asyncio.sleep(1)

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
      for outcome in OUTCOMES:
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

  def windows(self, now: float) -> list[Window]:
    found = []
    for label, span in (("Last hour", HOUR), ("Last 24 hours", DAY)):
      requests, errors = self._store.traffic_totals(int(now - span) // HOUR * HOUR)
      found.append(
        Window(
          label,
          requests,
          errors,
          self._store.failed_sign_in_count(now - span),
          sum(t >= now - span for t in self._lockout_times),
        )
      )
    return found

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
