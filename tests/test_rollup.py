from datetime import UTC, datetime

from kelso.jobs import EVERY, JOBS
from kelso.lib import metric as rollup
from kelso.lib.config import load_config
from kelso.lib.kelso import KelsoCtx
from kelso.lib.logtab import LogTab
from kelso.lib.views import metrics_view

HOUR = 3600
NOW = int(datetime(2026, 6, 15, 12, 30, tzinfo=UTC).timestamp())
CPU = "gauge/host_cpu_used_ratio"


def _ctx() -> KelsoCtx:
  cfg = load_config()
  assert cfg is not None
  return KelsoCtx(cfg)


def _ts(t: int) -> str:
  return datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", "Z")


def _record(ctx: KelsoCtx, readings: list[tuple[int, str, float]]) -> None:
  with ctx.config.metrics_log.open("a") as f:
    for t, key, value in sorted(readings):
      f.write(f"{_ts(t)}\tset\t{key}\t{value}\n")


def _rollups(ctx: KelsoCtx, tier: rollup.Tier) -> list[tuple[str, rollup.Rollup]]:
  return rollup._stored(tier.path(ctx))


def test_rollup_keeps_each_buckets_low_high_and_average(kelso_env):
  ctx = _ctx()
  two_hours_ago = NOW - 2 * HOUR
  _record(
    ctx,
    [
      (two_hours_ago + 60, CPU, 0.1),
      (two_hours_ago + 360, CPU, 0.5),
      (two_hours_ago + 660, CPU, 0.3),
      (two_hours_ago + 60, "gauge/host_mem_used_ratio", 0.6),
      # The hour and the day still filling wait for the next run.
      (NOW - 60, CPU, 0.9),
    ],
  )
  assert rollup.rollup_metrics(ctx, NOW) == {"hourly": 2, "daily": 0}
  [(_, cpu), (_, mem)] = _rollups(ctx, rollup.HOURLY)
  assert (cpu.t, cpu.low, cpu.high) == (two_hours_ago - HOUR // 2, 0.1, 0.5)
  assert abs(cpu.mean - 0.3) < 1e-9
  assert (mem.low, mem.high, mem.mean) == (0.6, 0.6, 0.6)
  line = rollup.HOURLY.path(ctx).read_text().splitlines()[-2]
  assert line.endswith(f"\tset\t{CPU}\t2026-06-15T10:00:00Z 0.1 0.5 0.3")


def test_rollup_does_not_roll_a_bucket_up_twice(kelso_env):
  ctx = _ctx()
  _record(ctx, [(NOW - 30 * HOUR, CPU, 0.2), (NOW - 2 * HOUR, CPU, 0.4)])
  assert rollup.rollup_metrics(ctx, NOW) == {"hourly": 2, "daily": 1}
  assert rollup.rollup_metrics(_ctx(), NOW) == {"hourly": 0, "daily": 0}
  # An hour later one more hour has finished, and no day has.
  _record(ctx, [(NOW - 30 * 60, CPU, 0.6)])
  assert rollup.rollup_metrics(_ctx(), NOW + HOUR) == {"hourly": 1, "daily": 0}
  assert len(_rollups(ctx, rollup.HOURLY)) == 3


def test_rollup_drops_what_each_log_is_past_keeping(kelso_env):
  ctx = _ctx()
  day = rollup.DAY
  _record(
    ctx,
    [
      (NOW - 400 * day, CPU, 0.1),
      (NOW - 40 * day, CPU, 0.2),
      (NOW - 10 * day, CPU, 0.3),
      (NOW - 2 * day, CPU, 0.4),
      (NOW - 60, CPU, 0.5),
      # A gauge that stopped reporting keeps its last reading.
      (NOW - 10 * day, "gauge/cpu_used_ratio/gone", 0.7),
    ],
  )
  rollup.rollup_metrics(ctx, NOW)

  raw = LogTab(ctx.config.metrics_log).history()
  assert [(k, float(e.value)) for k, e in raw] == [
    ("gauge/cpu_used_ratio/gone", 0.7),
    (CPU, 0.4),
    (CPU, 0.5),
  ]
  hourly = [r.mean for k, r in _rollups(ctx, rollup.HOURLY) if k == CPU]
  assert hourly == [0.4]
  daily = [r.mean for k, r in _rollups(ctx, rollup.DAILY) if k == CPU]
  assert daily == [0.2, 0.3, 0.4]


def test_metrics_view_buckets_a_span_by_its_length(kelso_env, monkeypatch):
  ctx = _ctx()
  _record(ctx, [(NOW - 10 * rollup.DAY, CPU, 0.2), (NOW - 26 * HOUR, CPU, 0.4)])
  rollup.rollup_metrics(ctx, NOW)
  # Read after the job ran but before its next run: not rolled up yet.
  _record(ctx, [(NOW - 120, CPU, 0.6), (NOW - 60, CPU, 0.8)])
  monkeypatch.setattr("kelso.lib.views.datetime", _At(NOW))

  def view(hours):
    body = metrics_view(_ctx(), "host_", hours)
    return body["step"], body["metrics"]["host_cpu_used_ratio"]

  step, month = view(30 * 24)
  assert step == rollup.DAY and [p["v"] for p in month[:2]] == [0.2, 0.4]
  step, week = view(7 * 24)
  assert step == HOUR and [p["v"] for p in week] == [0.4, 0.7]
  assert week[-1] == {"t": NOW - HOUR // 2, "v": 0.7, "min": 0.6, "max": 0.8}
  step, day = view(24)
  assert step == 300 and [(p["v"], p["max"]) for p in day] == [(0.7, 0.8)]


def test_metrics_rollup_runs_daily():
  assert EVERY["metrics-rollup"] == "20 0 * * *"
  assert JOBS["metrics-rollup"].name == "metrics-rollup"


class _At:
  def __init__(self, now: int) -> None:
    self._now = datetime.fromtimestamp(now, UTC)

  def now(self, tz=None):
    return self._now
