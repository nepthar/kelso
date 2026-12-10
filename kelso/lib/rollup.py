"""Keeps the metrics small, and buckets gauges for whoever graphs them.
Readings are kept as recorded for a week, as hourly rollups for a day longer
and as daily rollups for a year (metricdb.py)."""

import time
from dataclasses import dataclass

from kelso.lib.kelso import KelsoCtx
from kelso.lib.metricdb import Rollup

DAY = 24 * 60 * 60
RAW_KEEP_S = 7 * DAY


@dataclass(frozen=True)
class Tier:
  name: str
  bucket_s: int
  keep_s: int


# The readings themselves, bucketed by how often they are taken; never stored.
READINGS = Tier("readings", 5 * 60, RAW_KEEP_S)
HOURLY = Tier("hourly", 60 * 60, 8 * DAY)
DAILY = Tier("daily", DAY, 366 * DAY)
TIERS = (HOURLY, DAILY)


def tier_for(span_s: int) -> Tier:
  """The tier a span that long is drawn from: a week by the hour, more by the day."""
  if span_s <= 2 * DAY:
    return READINGS
  return HOURLY if span_s <= 7 * DAY else DAILY


def rollup_metrics(ctx: KelsoCtx, now: int | None = None) -> dict[str, int]:
  """Roll every finished bucket up, then drop what each tier is past keeping."""
  now = int(time.time()) if now is None else now
  db = ctx.metrics_db
  written = {
    # The bucket still filling is left for the next run.
    tier.name: db.roll_up(
      tier.name, tier.bucket_s, now - now % tier.bucket_s, now - tier.keep_s
    )
    for tier in TIERS
  }
  db.drop_readings(now - RAW_KEEP_S)
  return written


def read_rollups(
  ctx: KelsoCtx, tier: Tier, prefix: str, since: int, now: int
) -> dict[str, list[Rollup]]:
  """A tier's rollups from `since`, ending with the buckets not rolled up yet."""
  db = ctx.metrics_db
  prefix = "gauge/" + prefix
  if tier is READINGS:
    return db.bucketed(prefix, tier.bucket_s, since, now + 1)
  by_key = db.stored(tier.name, prefix, since)
  start = max(db.stored_until(tier.name, tier.bucket_s), since - since % tier.bucket_s)
  for key, recent in db.bucketed(prefix, tier.bucket_s, start, now + 1).items():
    by_key.setdefault(key, []).extend(recent)
  return by_key
