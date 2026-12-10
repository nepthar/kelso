"""Reading the metrics apps serve on a `prometheus` port.

Understands only the counter and gauge lines of Prometheus text exposition.
"""

import logging
import math
import re
import time
import urllib.request

from kelso.lib.docker import running_apps
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import PortType
from kelso.lib.typed_ports import ports_of

logger = logging.getLogger("kelso.scrape")

FETCH_TIMEOUT_S = 2
MAX_SERIES = 500
MAX_BYTES = 1024 * 1024
# Each counter's last value and when it was read, by series key.
_counters_before: dict[str, tuple[float, float]] = {}

_SAMPLE = re.compile(r"([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)(?:\s+\S+)?")
_LABEL = r'\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"\s*'
_LABELS = re.compile(rf"(?:{_LABEL},)*(?:{_LABEL})?")


def parse_exposition(text: str) -> list[tuple[str, str, float]]:
  """Each counter and gauge sample as (series, type, value), in the order sent."""
  types: dict[str, str] = {}
  samples = []
  for line in text.splitlines():
    line = line.strip()
    if line.startswith("#"):
      parts = line.split()
      if len(parts) >= 4 and parts[1] == "TYPE":
        types[parts[2]] = parts[3]
      continue
    sample = _SAMPLE.fullmatch(line)
    if sample is None:
      continue
    name, labels, raw = sample.groups()
    kind = types.get(name)
    if kind not in ("counter", "gauge") or not _LABELS.fullmatch(labels or ""):
      continue
    try:
      value = float(raw)
    except ValueError:
      continue
    if math.isfinite(value):
      samples.append((name + _label_set(labels or ""), kind, value))
  return samples


def _label_set(labels: str) -> str:
  pairs = sorted(re.findall(_LABEL, labels))
  return "{" + ",".join(f'{k}="{v}"' for k, v in pairs) + "}" if pairs else ""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
  def redirect_request(self, *args, **kwargs):
    return None


# An app could otherwise send kelsod to another app's port, or anywhere.
_opener = urllib.request.build_opener(_NoRedirects)


def fetch_metrics(url: str) -> str:
  with _opener.open(url, timeout=FETCH_TIMEOUT_S) as response:
    return response.read(MAX_BYTES).decode("utf-8", errors="replace")


def record_app_metrics(ctx: KelsoCtx) -> int:
  """Record what each running app serves on its prometheus ports; the count recorded."""
  n = 0
  running = running_apps()
  for port in ports_of(PortType.PROMETHEUS, ctx):
    if port.app not in running:
      continue
    # A prometheus port is published on the host's loopback alone.
    url = f"http://127.0.0.1:{port.host_port}/metrics"
    try:
      samples = parse_exposition(fetch_metrics(url))
    except Exception as e:  # noqa: BLE001 - one app must not fail the job
      logger.warning("could not read metrics from %s at %s: %s", port.app, url, e)
      continue
    if len(samples) > MAX_SERIES:
      logger.warning(
        "%s sent %d metric series; kept the first %d",
        port.app,
        len(samples),
        MAX_SERIES,
      )
    n += _record(ctx, port.app, samples[:MAX_SERIES], time.monotonic())
  return n


def _record(
  ctx: KelsoCtx, app_id: str, samples: list[tuple[str, str, float]], now: float
) -> int:
  n = 0
  for series, kind, value in samples:
    key = f"app/{app_id}/{series}"
    if kind == "gauge":
      ctx.record_gauge(key, value)
      n += 1
      continue
    before = _counters_before.get(key)
    _counters_before[key] = (value, now)
    if before is None or value < before[0] or now <= before[1]:
      continue
    ctx.record_gauge(key, (value - before[0]) / (now - before[1]))
    n += 1
  return n
