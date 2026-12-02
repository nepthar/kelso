"""Keeps the metrics log small, and buckets gauges for whoever graphs them.
Readings are kept as recorded for a week, as hourly rollups for a day longer
and as daily rollups for a year, each tier in a logtab of its own beside the metrics
log. A rollup record is a gauge's key
with `<bucket start> <min> <max> <avg>` as its value: a logtab stamps a record
with the time it was written, which is not the time it is about."""

import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from kelso.lib.kelso import KelsoCtx
from kelso.lib.logtab import LogTab

DAY = 24 * 60 * 60
RAW_KEEP_S = 7 * DAY


@dataclass(frozen=True)
class Tier:
  name: str
  bucket_s: int
  keep_s: int

  def path(self, ctx: KelsoCtx) -> Path:
    return ctx.config.var_root / f"metrics-{self.name}.logtab"


# The readings themselves, bucketed by how often they are taken; never stored.
READINGS = Tier("readings", 5 * 60, RAW_KEEP_S)
HOURLY = Tier("hourly", 60 * 60, 8 * DAY)
DAILY = Tier("daily", DAY, 366 * DAY)
TIERS = (HOURLY, DAILY)


@dataclass(frozen=True, slots=True)
class Rollup:
  t: int
  low: float
  high: float
  mean: float

  def value(self) -> str:
    start = datetime.fromtimestamp(self.t, UTC).isoformat().replace("+00:00", "Z")
    return f"{start} {self.low:.10g} {self.high:.10g} {self.mean:.10g}"

  @staticmethod
  def parse(value: str) -> "Rollup | None":
    try:
      start, low, high, mean = value.split(" ")
      t = int(datetime.fromisoformat(start).timestamp())
      return Rollup(t, float(low), float(high), float(mean))
    except ValueError:
      return None


def tier_for(span_s: int) -> Tier:
  """The tier a span that long is drawn from: a week by the hour, more by the day."""
  if span_s <= 2 * DAY:
    return READINGS
  return HOURLY if span_s <= 7 * DAY else DAILY


def rollup_metrics(ctx: KelsoCtx, now: int | None = None) -> dict[str, int]:
  """Roll every finished bucket up, then drop what each log is past keeping.

  Only kelsod's job thread may call this: it compacts the logs in place.
  """
  now = int(time.time()) if now is None else now
  readings = ctx.metrics()
  written = {}
  for tier in TIERS:
    log = LogTab(tier.path(ctx), title=f"{tier.name} rollups of metrics.logtab")
    stored = _stored(tier.path(ctx))
    # The bucket still filling is left for the next run.
    fresh = _bucketed(readings, tier, _after(stored, tier), now - now % tier.bucket_s)
    for key, rollup in fresh:
      log.write(key, rollup.value())
    written[tier.name] = len(fresh)
    _trim(log, [r.t for _, r in [*stored, *fresh]], now - tier.keep_s)
  raw = ctx.metrics_log.history()
  _trim(ctx.metrics_log, [e.unix_seconds for _, e in raw], now - RAW_KEEP_S)
  return written


def read_rollups(
  ctx: KelsoCtx, tier: Tier, prefix: str, since: int, now: int
) -> dict[str, list[Rollup]]:
  """A tier's rollups from `since`, ending with the buckets not rolled up yet."""
  stored = _stored(tier.path(ctx))
  start = max(_after(stored, tier), since - since % tier.bucket_s)
  recent = _bucketed(ctx.metrics(), tier, start, now + 1)
  prefix = "gauge/" + prefix
  by_key: dict[str, list[Rollup]] = defaultdict(list)
  for key, rollup in [*stored, *recent]:
    if key.startswith(prefix) and rollup.t >= since:
      by_key[key].append(rollup)
  return dict(by_key)


def _stored(path: Path) -> list[tuple[str, Rollup]]:
  if not path.is_file():
    return []
  parsed = ((key, Rollup.parse(e.value)) for key, e in LogTab(path).history())
  return [(key, rollup) for key, rollup in parsed if rollup is not None]


def _after(stored: list[tuple[str, Rollup]], tier: Tier) -> int:
  """Where the first bucket not yet stored starts."""
  return max((r.t + tier.bucket_s for _, r in stored), default=0)


def _bucketed(
  readings: list[tuple[str, LogTab.Entry]], tier: Tier, start: int, end: int
) -> list[tuple[str, Rollup]]:
  """Rollups of the readings taken in [start, end), oldest bucket first."""
  values: dict[tuple[int, str], list[float]] = defaultdict(list)
  for key, entry in readings:
    t = entry.unix_seconds
    if not start <= t < end:
      continue
    try:
      values[(t - t % tier.bucket_s, key)].append(float(entry.value))
    except ValueError:
      continue
  return [
    (key, Rollup(bucket, min(vs), max(vs), sum(vs) / len(vs)))
    for (bucket, key), vs in sorted(values.items())
  ]


def _trim(log: LogTab, times: list[int], cutoff: int) -> None:
  """Drop the records older than `cutoff`. `times` is every record's time, in file order."""
  keep = sum(1 for t in times if t >= cutoff)
  if keep < len(times):
    # compact() also keeps each key's newest record, however old, so a gauge
    # that stopped reporting leaves one record behind.
    log.compact(keep)
