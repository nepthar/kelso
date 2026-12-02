"""Keeps the metrics log small, and buckets gauges for whoever graphs them.
Readings are kept as recorded for a week, as hourly rollups for a day longer
and as daily rollups for a year, each tier in a logtab of its own beside the metrics
log. A rollup record is a gauge's key
with `<bucket start> <min> <max> <avg>` as its value: a logtab stamps a record
with the time it was written, which is not the time it is about."""

import re
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psutil

from kelso.lib.docker import docker_run_command, load_kelso_run_unit_status
from kelso.lib.kelso import KelsoCtx
from kelso.lib.logtab import LogTab
from kelso.lib.util import path_size

CPU_SAMPLE_S = 0.2
# Busy and total CPU seconds when this process last recorded a reading.
_cpu_before: tuple[float, float] | None = None
# docker prints memory in binary units, and anything under 1 KiB in bytes.
_MEM_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}


@dataclass(frozen=True)
class KelsoDir:
  name: str
  description: str
  root: Callable[[KelsoCtx], Path]

  @property
  def gauge(self) -> str:
    return f"{self.name}_size_bytes"


KELSO_DIRS = (
  KelsoDir(
    "repos",
    "Application repository folders",
    lambda ctx: ctx.config.repos_root,
  ),
  KelsoDir(
    "backups",
    "The backup repository: every backup of every app and of kelso",
    lambda ctx: ctx.config.backups_root,
  ),
  KelsoDir(
    "var",
    "Loaded apps, logs, locks, sockets, and temporary files",
    lambda ctx: ctx.config.var_root,
  ),
)


def record_app_volume_sizes(ctx: KelsoCtx, app: str, kinds: tuple[str, ...]) -> int:
  """Measure one app's volumes of these kinds now, rather than at the next hour."""
  n = 0
  for kind in kinds:
    app_dir = ctx.config.volume_roots[kind] / app
    if not app_dir.is_dir():
      continue
    for volume_dir in app_dir.iterdir():
      if not volume_dir.is_dir():
        continue
      ctx.record_gauge(
        f"volume_size_bytes/{app}/{kind}/{volume_dir.name}", path_size(volume_dir)
      )
      n += 1
  return n


def record_volume_sizes(ctx: KelsoCtx) -> int:
  n = 0
  for kind, root in ctx.config.volume_roots.items():
    if not root.is_dir():
      continue
    for app_dir in root.iterdir():
      if app_dir.is_dir():
        n += record_app_volume_sizes(ctx, app_dir.name, (kind,))
  # `app` volumes are not under a volume root: they are the loaded bundle's own
  # files, symlinked into `var/run/<app>/volumes/app/`.
  if ctx.config.run_root.is_dir():
    for app_dir in ctx.config.run_root.iterdir():
      app_volumes = app_dir / "volumes" / "app"
      if not app_volumes.is_dir():
        continue
      # `exists` rather than `is_dir`: an app volume may name a single file
      # (`pkg -> ../../app_bundle/package.json`), and `path_size` sizes either.
      for entry in app_volumes.iterdir():
        if not entry.exists():
          continue
        ctx.record_gauge(
          f"volume_size_bytes/{app_dir.name}/app/{entry.name}",
          path_size(entry),
        )
        n += 1
  for tag, volume in ctx.config.host_volumes.items():
    if not volume.path.exists():
      continue
    ctx.record_gauge(f"volume_size_bytes//host/{tag}", path_size(volume.path))
    n += 1
  for entry in KELSO_DIRS:
    root = entry.root(ctx)
    if not root.exists():
      continue
    ctx.record_gauge(entry.gauge, path_size(root))
    n += 1
  return n


def record_host_stats(ctx: KelsoCtx) -> int:
  n = 0
  cpu = cpu_used_since_last()
  if cpu is None:
    # Nothing to measure from yet: kelsod just started, or this is a one-off run.
    cpu = cpu_used_ratio()
  if cpu is not None:
    ctx.record_gauge("host_cpu_used_ratio", cpu)
    n += 1
  mem = mem_used_ratio()
  if mem is not None:
    ctx.record_gauge("host_mem_used_ratio", mem)
    n += 1
  swap = swap_used_ratio()
  if swap is not None:
    ctx.record_gauge("host_swap_used_ratio", swap)
    n += 1
  ctx.record_gauge("host_process_count", len(psutil.pids()))
  n += 1
  for disk in kelso_disks(ctx):
    ratio = drive_used_ratio(disk.mountpoint)
    if ratio is None:
      continue
    ctx.record_gauge(disk.gauge, ratio)
    n += 1
  return n + record_app_stats(ctx)


def cpu_used_ratio(*, sample_s: float = CPU_SAMPLE_S) -> float:
  return psutil.cpu_percent(interval=sample_s) / 100.0


def cpu_used_since_last() -> float | None:
  """Average CPU use since this process last asked; None the first time."""
  global _cpu_before
  times = psutil.cpu_times()
  # Linux counts guest time inside user time as well.
  total = sum(times) - getattr(times, "guest", 0) - getattr(times, "guest_nice", 0)
  busy = total - times.idle - getattr(times, "iowait", 0)
  before, _cpu_before = _cpu_before, (busy, total)
  if before is None or total <= before[1]:
    return None
  return max(0.0, min(1.0, (busy - before[0]) / (total - before[1])))


def mem_used_ratio() -> float | None:
  vm = psutil.virtual_memory()
  if vm.total <= 0:
    return None
  return max(0.0, min(1.0, 1 - vm.available / vm.total))


def swap_used_ratio() -> float | None:
  swap = psutil.swap_memory()
  if swap.total <= 0:
    return None
  return max(0.0, min(1.0, swap.percent / 100.0))


@dataclass(frozen=True)
class KelsoDisk:
  device: str
  mountpoint: Path
  # Volume kinds, kelso's own directories, and host volumes as `<tag> (host)`.
  holds: tuple[str, ...]

  @property
  def gauge(self) -> str:
    return f"host_drive_used_ratio/{Path(self.device).name or 'root'}"


def kelso_disks(ctx: KelsoCtx) -> list[KelsoDisk]:
  places = [
    *sorted(ctx.config.volume_roots.items()),
    *((entry.name, entry.root(ctx)) for entry in KELSO_DIRS),
    *((f"{tag} (host)", v.path) for tag, v in sorted(ctx.config.host_volumes.items())),
  ]
  holds: dict[tuple[str, Path], list[str]] = {}
  for name, path in places:
    filesystem = filesystem_of(path)
    if filesystem is not None:
      holds.setdefault(filesystem, []).append(name)
  return [
    KelsoDisk(device, mountpoint, tuple(names))
    for (device, mountpoint), names in holds.items()
  ]


def filesystem_of(path: Path) -> tuple[str, Path] | None:
  try:
    device = path.stat().st_dev
  except OSError:
    return None
  matches = []
  for part in psutil.disk_partitions(all=True):
    try:
      if Path(part.mountpoint).stat().st_dev == device:
        matches.append(part)
    except OSError:
      continue
  if not matches:
    return None
  # By device id, since a path prefix can lie (macOS firmlinks /Users onto the
  # data volume). APFS also gives `/` the data volume's id; the deeper mount is
  # the real one.
  part = max(matches, key=lambda p: len(p.mountpoint))
  return part.device, Path(part.mountpoint)


def drive_used_ratio(mount: Path) -> float | None:
  try:
    usage = psutil.disk_usage(str(mount))
  except OSError:
    return None
  if usage.total <= 0:
    return None
  return usage.used / usage.total


def record_app_stats(ctx: KelsoCtx) -> int:
  by_id = _container_stats()
  if not by_id:
    return 0
  n = 0
  for app_id, units in load_kelso_run_unit_status().items():
    stats = [
      found
      for unit in units
      if unit.state.lower() == "running"
      and (found := _stats_for(unit.container_id, by_id)) is not None
    ]
    if not stats:
      continue
    # An app is the sum of its run units.
    ctx.record_gauge(f"cpu_used_ratio/{app_id}", sum(s.cpu for s in stats))
    ctx.record_gauge(f"mem_used_bytes/{app_id}", sum(s.mem_bytes for s in stats))
    ctx.record_gauge(f"process_count/{app_id}", sum(s.processes for s in stats))
    n += 3
  return n


@dataclass(frozen=True)
class ContainerStats:
  # One busy CPU is 1.0.
  cpu: float
  mem_bytes: int
  processes: int


def _container_stats() -> dict[str, ContainerStats]:
  result = docker_run_command(["stats", "--no-stream"], check=False)
  if result.returncode != 0:
    return {}
  out: dict[str, ContainerStats] = {}
  for row in result.data:
    cid = row.get("ID") or row.get("Container") or ""
    if not cid:
      continue
    pids = str(row.get("PIDs") or "")
    out[cid] = ContainerStats(
      _pct(row.get("CPUPerc")),
      _mem_bytes(row.get("MemUsage")),
      int(pids) if pids.isdigit() else 0,
    )
  return out


def _stats_for(
  container_id: str, by_id: dict[str, ContainerStats]
) -> ContainerStats | None:
  if container_id in by_id:
    return by_id[container_id]
  for cid, stats in by_id.items():
    if container_id.startswith(cid) or cid.startswith(container_id):
      return stats
  return None


def _pct(raw: str | None) -> float:
  if not raw:
    return 0.0
  try:
    return float(raw.strip().rstrip("%")) / 100.0
  except ValueError:
    return 0.0


def _mem_bytes(raw: str | None) -> int:
  """The used half of docker's `454.4MiB / 1000MiB`, in bytes."""
  used = re.fullmatch(r"([0-9.]+)([A-Za-z]+)", (raw or "").split("/")[0].strip())
  if used is None or used[2] not in _MEM_UNITS:
    return 0
  try:
    return int(float(used[1]) * _MEM_UNITS[used[2]])
  except ValueError:
    return 0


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
