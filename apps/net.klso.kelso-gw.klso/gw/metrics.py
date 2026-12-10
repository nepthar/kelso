"""What happens at the gateway: counters for kelso at :8002/metrics, and the Status page's numbers.

Follows Traefik's access log once, counting requests by app and adding each
address's requests to the hourly `traffic` table. Sign-in attempts are counted
and recorded by whoever checks them. A label never holds an address, a user or a
path. History comes back from kelsod, which collects the counters.

Traefik has Prometheus metrics of its own, and they are not used: they carry no
client address, so the access log has to be read anyway, and they count by
router, status code and method, which is hundreds of series where this is a few
per app.
"""

import asyncio
import json
import logging
import os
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


class AccessLog:
  """Traefik's access log, held open: each whole line once, and trimmed when long."""

  def __init__(self, path: Path, max_bytes: int = ACCESS_LOG_BYTES):
    self.path = path
    self.max_bytes = max_bytes
    self._file = None
    self._part = b""
    # What was logged before this start was counted by the last one.
    self._skip = True

  def read(self) -> list[bytes]:
    """The whole lines added since the last read."""
    if self._file is None:
      try:
        self._file = self.path.open("rb")
      except OSError:
        # Traefik has not made it yet; when it does, all of it is new.
        self._skip = False
        return []
      if self._skip:
        self._file.seek(0, os.SEEK_END)
    *lines, self._part = (self._part + self._file.read()).split(b"\n")
    if rotate_access_log(self.path, max_bytes=self.max_bytes):
      self._file.seek(0)
      self._part = b""
    return lines


def rotate_access_log(
  access_log: Path, *, max_bytes: int = ACCESS_LOG_BYTES, keep: int = ACCESS_LOG_KEEP
) -> bool:
  """Copy-truncates `access_log` past `max_bytes`, keeping `keep` rotated copies.

  Traefik holds an open fd in another container, so copy-then-truncate keeps
  it appending to the live path without needing a signal across containers.
  """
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
  """The Status page's top-line numbers for one span of time."""

  label: str
  requests: int
  errors: int
  failed_sign_ins: int
  lockouts: int


class Graph(NamedTuple):
  """A History graph: `line` is its polyline's points in a GRAPH_WIDTH by GRAPH_HEIGHT box.

  With fewer than two readings there is no line: `only` is the one there is, if any.
  """

  title: str
  line: str
  peak: float
  only: float | None = None


class Metrics:
  """The gateway's counters, its pending traffic rows, and its reads of kelsod's history."""

  def __init__(self, store, routes, *, socket_path: str = "", app_id: str = ""):
    self._store = store
    self._routes = routes
    self._socket = socket_path
    self._app_id = app_id
    self.requests: Counter = Counter()
    self.attempts: Counter = Counter()
    self.lockouts = 0
    self._lockout_times: deque = deque()
    # (hour, address, host) -> [requests, errors], until the next flush.
    self.traffic: dict[tuple[int, str, str], list[int]] = {}
    self.fetch = self._ask_kelsod

  def take(self, line: bytes, now: float) -> None:
    """Counts one line of the access log."""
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
    """Counts and records one sign-in attempt."""
    self.attempts[(kind, outcome)] += 1
    # A refused attempt is only counted: nothing limits how many a locked-out
    # address can send, and each would be a row.
    if outcome != "refused":
      self._store.add_sign_in_attempt(kind, address, app, account, outcome)

  def lockout(self) -> None:
    now = time.time()
    self.lockouts += 1
    self._lockout_times.append(now)
    while self._lockout_times[0] < now - DAY:
      self._lockout_times.popleft()

  async def flush(self, now: float) -> None:
    """Adds the pending traffic to gateway.db and deletes old rows, off the event loop."""
    counts, self.traffic = self.traffic, {}
    try:
      await asyncio.to_thread(self._store.record_traffic, counts, now)
    except Exception:
      # Kept for the next flush: a full disk or a locked database passes.
      log.exception("could not record traffic")
      for key, (requests, errors) in counts.items():
        pending = self.traffic.setdefault(key, [0, 0])
        pending[0] += requests
        pending[1] += errors

  async def run(self, access_log: Path) -> None:
    """Follows the access log, trimming it, and flushes traffic once a minute."""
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

  def text(self) -> str:
    """The counters in Prometheus' text format.

    Every series is there from the start, at 0: kelso reads a counter's rate
    from two readings, so one that first appears at 5 would lose the 5.
    """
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
    out += [
      "# TYPE gw_lockouts_total counter",
      f"gw_lockouts_total {self.lockouts}",
      "# TYPE gw_visitor_sessions gauge",
      f"gw_visitor_sessions {self._store.live_visitor_session_count()}",
    ]
    return "\n".join(out) + "\n"

  def windows(self, now: float) -> list[Window]:
    """The last hour and the last 24 hours. Traffic counts whole hours, so up to an hour more."""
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

  def history(self) -> list[Graph] | None:
    """24 hours of requests and sign-in attempts a second, from kelsod; None without it."""
    try:
      reply = self.fetch()
      prefix = f"app/{self._app_id}/"
      since, until = reply["since"], reply["until"]
      return [
        _graph(title, _sum(reply["metrics"], prefix, name), since, until)
        for title, name in (
          ("Requests a second", "gw_requests_total"),
          ("Sign-in attempts a second", "gw_sign_in_attempts_total"),
        )
      ]
    except Exception as e:
      log.info("no history from kelsod: %s", e)
      return None


def _sum(metrics: dict, prefix: str, name: str) -> list[tuple[int, float]]:
  """Each bucket's total over every series of `name`."""
  buckets: dict[int, float] = {}
  for key, points in metrics.items():
    if key.removeprefix(prefix).partition("{")[0] != name:
      continue
    for point in points:
      buckets[point["t"]] = buckets.get(point["t"], 0.0) + point["v"]
  return sorted(buckets.items())


def _graph(title, points, since, until) -> Graph:
  peak = max((v for _, v in points), default=0.0)
  if len(points) < 2:
    return Graph(title, "", peak, points[0][1] if points else None)
  span = max(until - since, 1)

  def xy(t, v):
    x = (t - since) / span * GRAPH_WIDTH
    y = GRAPH_HEIGHT - (v / peak * GRAPH_HEIGHT if peak else 0)
    return f"{x:.1f},{y:.1f}"

  return Graph(title, " ".join(xy(t, v) for t, v in points), peak)


def build_metrics(gw) -> FastAPI:
  """The :8002 app: GET /metrics and nothing else."""
  app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

  @app.get("/metrics")
  async def metrics():
    return PlainTextResponse(
      gw.metrics.text(), media_type="text/plain; version=0.0.4; charset=utf-8"
    )

  return app
