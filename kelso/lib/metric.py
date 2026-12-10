import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil

from kelso.lib.docker import docker_run_command, load_kelso_run_unit_status
from kelso.lib.kelso import KelsoCtx
from kelso.lib.scrape import record_app_metrics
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
  return n + record_app_stats(ctx) + record_app_metrics(ctx)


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
