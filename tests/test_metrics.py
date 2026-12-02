from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from kelso.jobs.metrics import HostMetricsJob, VolumeMetricsJob
from kelso.jobs.runner import EVERY
from kelso.lib import activity
from kelso.lib.config import load_config
from kelso.lib.kelso import KelsoCtx
from kelso.lib.logtab import LogTab
from kelso.lib.metric import (
  KelsoDisk,
  _mem_bytes,
  _pct,
  cpu_used_ratio,
  cpu_used_since_last,
  drive_used_ratio,
  kelso_disks,
  mem_used_ratio,
  record_host_stats,
  record_volume_sizes,
  swap_used_ratio,
)


def _ctx(kelso_env) -> KelsoCtx:
  cfg = load_config()
  assert cfg is not None
  return KelsoCtx(cfg)


def test_volume_metrics_records_each_directory(kelso_env):
  data = kelso_env.volumes_root / "data" / "demo.app" / "uploads"
  data.mkdir(parents=True)
  (data / "blob").write_bytes(b"x" * 100)
  leftover = kelso_env.volumes_root / "temp" / "gone.app" / "scratch"
  leftover.mkdir(parents=True)
  (leftover / "tmp").write_bytes(b"y" * 40)
  media = kelso_env.root / "external-data"
  media.mkdir()
  (media / "clip").write_bytes(b"z" * 20)
  backups = kelso_env.root / "backups"
  backups.mkdir()
  (backups / "blob").write_bytes(b"s" * 50)

  ctx = _ctx(kelso_env)
  job = VolumeMetricsJob.call({}, ctx, started_by=activity.BY_KELSOD)
  assert job.state == "done"

  gauges = {k: int(e.value) for k, e in ctx.read_gauges("").items()}
  assert gauges["gauge/volume_size_bytes/demo.app/data/uploads"] == 100
  assert gauges["gauge/volume_size_bytes/gone.app/temp/scratch"] == 40
  assert gauges["gauge/volume_size_bytes//host/media"] == 20
  assert gauges["gauge/backups_size_bytes"] == 50
  assert gauges["gauge/var_size_bytes"] > 0
  assert activity.list_runs(ctx) == []
  assert job.log is None


def test_host_metrics_records_disk_and_app_stats(kelso_env, monkeypatch):
  kelso_env.set_containers(
    [
      {
        "app_id": "demo.app",
        "run_unit": "main",
        "id": "abc123",
        "state": "running",
        "cpu_perc": "25.00%",
        "mem_usage": "100MiB / 1000MiB",
        "pids": "3",
      },
      {
        "app_id": "demo.app",
        "run_unit": "worker",
        "id": "def456",
        "state": "running",
        "cpu_perc": "50.00%",
        "mem_usage": "1.5GiB / 7.7GiB",
        "pids": "12",
      },
    ]
  )
  monkeypatch.setattr("kelso.lib.metric.cpu_used_since_last", lambda: 0.4)
  monkeypatch.setattr("kelso.lib.metric.mem_used_ratio", lambda: 0.5)
  monkeypatch.setattr("kelso.lib.metric.swap_used_ratio", lambda: 0.1)
  monkeypatch.setattr(
    "kelso.lib.metric.kelso_disks",
    lambda _ctx: [KelsoDisk("/dev/root", Path("/"), ("data",))],
  )
  monkeypatch.setattr("kelso.lib.metric.drive_used_ratio", lambda _p: 0.25)

  ctx = _ctx(kelso_env)
  HostMetricsJob.call({}, ctx, started_by=activity.BY_KELSOD)

  gauges = {k: float(e.value) for k, e in ctx.read_gauges("").items()}
  assert gauges["gauge/host_cpu_used_ratio"] == 0.4
  assert gauges["gauge/host_mem_used_ratio"] == 0.5
  assert gauges["gauge/host_swap_used_ratio"] == 0.1
  assert gauges["gauge/host_drive_used_ratio/root"] == 0.25
  # An app is the sum of its run units.
  assert gauges["gauge/cpu_used_ratio/demo.app"] == 0.75
  assert gauges["gauge/mem_used_bytes/demo.app"] == 100 * 1024**2 + 1.5 * 1024**3
  assert gauges["gauge/process_count/demo.app"] == 15
  assert gauges["gauge/host_process_count"] > 0
  assert activity.list_runs(ctx) == []


def test_metric_jobs_are_on_the_kelsod_schedule():
  assert EVERY["host-metrics"] == "*/5 * * * *"
  assert EVERY["volume-metrics"] == "0 * * * *"


def test_cpu_used_ratio_from_psutil(monkeypatch):
  monkeypatch.setattr("kelso.lib.metric.psutil.cpu_percent", lambda interval=None: 40.0)
  assert cpu_used_ratio() == 0.4


def test_cpu_used_since_last_averages_over_the_gap(monkeypatch):
  Times = namedtuple("Times", "user system idle")
  readings = iter(
    [Times(10.0, 0.0, 90.0), Times(40.0, 10.0, 150.0), Times(40.0, 10.0, 250.0)]
  )

  monkeypatch.setattr("kelso.lib.metric._cpu_before", None)
  monkeypatch.setattr("kelso.lib.metric.psutil.cpu_times", lambda: next(readings))
  # Nothing to measure from the first time; then 40 busy seconds of 100, then none.
  assert cpu_used_since_last() is None
  assert cpu_used_since_last() == 0.4
  assert cpu_used_since_last() == 0.0


def test_record_host_stats_samples_cpu_until_it_has_a_gap(kelso_env, monkeypatch):
  monkeypatch.setattr("kelso.lib.metric.cpu_used_since_last", lambda: None)
  monkeypatch.setattr("kelso.lib.metric.cpu_used_ratio", lambda: 0.3)
  ctx = _ctx(kelso_env)
  record_host_stats(ctx)
  assert ctx.read_gauges("host_cpu")["gauge/host_cpu_used_ratio"].value == "0.3"


def test_mem_used_ratio_from_available(monkeypatch):
  monkeypatch.setattr(
    "kelso.lib.metric.psutil.virtual_memory",
    lambda: SimpleNamespace(total=1000, available=250),
  )
  assert mem_used_ratio() == 0.75


def test_swap_used_ratio_skips_when_there_is_none(monkeypatch):
  monkeypatch.setattr(
    "kelso.lib.metric.psutil.swap_memory",
    lambda: SimpleNamespace(total=0, percent=0.0),
  )
  assert swap_used_ratio() is None


def test_kelso_disks_say_what_of_kelso_each_one_holds(kelso_env):
  assert kelso_env.run("load", "net.klso.basic-features").returncode == 0
  [disk] = kelso_disks(_ctx(kelso_env))
  assert {"data", "temp", "repos", "var"} <= set(disk.holds)
  assert disk.gauge == f"host_drive_used_ratio/{Path(disk.device).name or 'root'}"


def test_drive_used_ratio(monkeypatch):
  monkeypatch.setattr(
    "kelso.lib.metric.psutil.disk_usage",
    lambda _p: SimpleNamespace(total=100, used=25),
  )
  assert drive_used_ratio(Path("/")) == 0.25


def test_mem_bytes_parses_dockers_used_and_limit():
  assert _mem_bytes("454.4MiB / 1000MiB") == int(454.4 * 1024**2)
  assert _mem_bytes("1.5GiB / 7.748GiB") == int(1.5 * 1024**3)
  assert _mem_bytes("512B / 0B") == 512
  assert _mem_bytes(None) == 0
  assert _mem_bytes("nope") == 0


def test_pct_parses_docker_percent():
  assert _pct("12.50%") == 0.125
  assert _pct("0.00%") == 0.0
  assert _pct(None) == 0.0
  assert _pct("nope") == 0.0


def test_record_host_stats_skips_unavailable_gauges(kelso_env, monkeypatch):
  monkeypatch.setattr("kelso.lib.metric.cpu_used_since_last", lambda: None)
  monkeypatch.setattr("kelso.lib.metric.cpu_used_ratio", lambda: None)
  monkeypatch.setattr("kelso.lib.metric.mem_used_ratio", lambda: None)
  monkeypatch.setattr("kelso.lib.metric.swap_used_ratio", lambda: None)
  monkeypatch.setattr(
    "kelso.lib.metric.kelso_disks",
    lambda _ctx: [KelsoDisk("/dev/root", Path("/"), ("data",))],
  )
  monkeypatch.setattr("kelso.lib.metric.drive_used_ratio", lambda _p: 0.3)
  ctx = _ctx(kelso_env)
  n = record_host_stats(ctx)
  # The disk and the process count: neither can be unavailable.
  assert n == 2
  assert (
    ctx.read_gauges("host_drive_used_ratio/")["gauge/host_drive_used_ratio/root"].value
    == "0.3"
  )


def test_record_volume_sizes_skips_missing_host_paths(kelso_env):
  ctx = _ctx(kelso_env)
  n = record_volume_sizes(ctx)
  # var/ and repos/ exist in a fresh root; backups/ does not until init makes it.
  assert n == 2
  assert ctx.read_gauges("volume_size_bytes/") == {}
  assert "gauge/var_size_bytes" in ctx.read_gauges("var_size_bytes")
  assert "gauge/repos_size_bytes" in ctx.read_gauges("repos_size_bytes")
  assert ctx.read_gauges("backups_size_bytes") == {}


def test_history_gauges_keeps_points_from_since(kelso_env):
  ctx = _ctx(kelso_env)
  now = int(datetime.now(UTC).timestamp())
  old = (
    (datetime.now(UTC) - timedelta(hours=3))
    .isoformat(timespec="seconds")
    .replace("+00:00", "Z")
  )
  with ctx.config.metrics_log.open("a") as f:
    f.write(f"{old}\tset\tgauge/host_cpu_used_ratio\t0.9\n")
  ctx.record_gauge("host_cpu_used_ratio", 0.2)
  ctx.record_gauge("host_mem_used_ratio", 0.5)

  cpu = ctx.history_gauges("host_cpu_used_ratio", now - 3600)
  assert [float(e.value) for e in cpu["gauge/host_cpu_used_ratio"]] == [0.2]
  host = ctx.history_gauges("host_", now - 3600)
  assert set(host) == {
    "gauge/host_cpu_used_ratio",
    "gauge/host_mem_used_ratio",
  }


def test_a_context_reads_the_metrics_log_once(kelso_env, monkeypatch):
  _ctx(kelso_env).record_gauge("host_cpu_used_ratio", 0.2)
  parses = []
  history = LogTab.history
  monkeypatch.setattr(
    LogTab, "history", lambda self, *a: parses.append(1) or history(self, *a)
  )
  ctx = _ctx(kelso_env)
  assert ctx.read_gauges("host_cpu")
  assert ctx.history_gauges("host_", 0)
  assert len(parses) == 1
  assert _ctx(kelso_env).read_gauges("host_cpu")
  assert len(parses) == 2
