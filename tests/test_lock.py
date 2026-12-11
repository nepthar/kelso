import json
import os

import pytest
from filelock import FileLock

from kelso.lib.config import load_config_file
from kelso.lib.kelso import KelsoCtx


def _holder(path) -> dict:
  return json.loads(path.read_text())


def test_the_lock_is_recorded_in_the_lockfile(kelso_env):
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  assert (
    ctx.config.kelso_lockfile_path == kelso_env.root / "var" / "lock" / "kelso.lock"
  )

  with ctx.kelso_lock("ps"):
    held = _holder(ctx.config.kelso_lockfile_path)
    assert held["by"] == "ps"
    assert held["pid"] == os.getpid()
    assert "at" in held
    assert "state" not in held

  released = _holder(ctx.config.kelso_lockfile_path)
  assert released["by"] == "ps"
  assert released["pid"] == os.getpid()


def test_the_lock_timeout_message_names_the_holder(kelso_env):
  with FileLock(kelso_env.kelso_lockfile_path):
    kelso_env.kelso_lockfile_path.write_text(
      json.dumps(
        {"by": "start ports-demo", "pid": 999999, "at": "2026-01-01T00:00:00Z"}
      )
    )
    blocked = kelso_env.run("ps")

  assert blocked.returncode == 1
  assert "start ports-demo" in blocked.stderr
  assert "999999" in blocked.stderr


def test_the_recorded_holder_is_the_command_not_the_argv(kelso_env):
  app_id = "net.klso.basic-features"
  assert kelso_env.run("load", app_id).returncode == 0
  assert (
    kelso_env.run("config", app_id, "admin_pass=-", input="hunter2").returncode == 0
  )

  recorded = kelso_env.kelso_lockfile_path.read_text()
  assert "hunter2" not in recorded
  assert _holder(kelso_env.kelso_lockfile_path)["by"] == f"config {app_id}"


def test_a_held_lock_makes_a_command_give_up_with_a_reason(kelso_env, monkeypatch):
  lock = FileLock(kelso_env.kelso_lockfile_path)

  # Free when nothing is running.
  lock.acquire(timeout=0)
  lock.release()

  # Kelso asks to wait 7 seconds; the test does not.
  monkeypatch.setenv("KELSO_LOCK_TIMEOUT", "7")
  asked = []
  acquire = FileLock.acquire

  def no_wait(self, timeout=None, **kwargs):
    asked.append(timeout)
    return acquire(self, timeout=0, **kwargs)

  monkeypatch.setattr(FileLock, "acquire", no_wait)
  with lock:
    result = kelso_env.run("ps")
  monkeypatch.setattr(FileLock, "acquire", acquire)

  assert result.returncode == 1
  assert "Another process has locked kelso" in result.stderr
  assert "7 seconds" in result.stderr
  assert asked[-1] == 7

  # ...and it proceeds again once released.
  assert kelso_env.run("ps").returncode == 0


def test_a_second_kelso_process_waits_on_the_first(kelso_env):
  with FileLock(kelso_env.kelso_lockfile_path):
    result = kelso_env.run_subprocess("ps", timeout=30)

  assert result.returncode == 1
  assert "Another process has locked kelso" in result.stderr


def test_cmd_does_not_hold_the_kelso_lock(kelso_env):
  _load_cmd_demo(kelso_env)

  with FileLock(kelso_env.kelso_lockfile_path):
    ran = kelso_env.run("cmd", "cmd-demo", "ping")
    blocked = kelso_env.run("ps")

  assert ran.returncode == 0, ran.stderr
  assert "locked kelso" not in ran.stderr
  assert blocked.returncode == 1
  assert "Another process has locked kelso" in blocked.stderr


def test_cmd_holds_the_app_lock(kelso_env):
  _load_cmd_demo(kelso_env)
  assert kelso_env.run("load", "routes-demo").returncode == 0
  lock = FileLock(kelso_env.app_lockfile_path("cmd-demo"))
  with lock:
    blocked = kelso_env.run("cmd", "cmd-demo", "ping")
    other = kelso_env.run("start", "routes-demo")

  assert blocked.returncode == 1
  assert "locked app cmd-demo" in blocked.stderr
  assert other.returncode == 0, other.stderr


def _load_cmd_demo(kelso_env):
  app = kelso_env.local_repo / "cmd-demo.klso"
  app.mkdir()
  (app / "manifest.toml").write_text(
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine:latest"
cmd = ["/bin/sh", "-c", "sleep infinity"]

[commands.ping]
cmd = "echo pong"
"""
  )
  assert kelso_env.run("load", "cmd-demo").returncode == 0


def test_logs_does_not_hold_the_kelso_lock(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0

  with FileLock(kelso_env.kelso_lockfile_path):
    tailed = kelso_env.run("logs", "ports-demo")
    # ...while a state-changing command still waits and gives up.
    blocked = kelso_env.run("ps")

  assert tailed.returncode == 0, tailed.stderr
  assert "locked kelso" not in tailed.stderr
  assert blocked.returncode == 1
  assert "Another process has locked kelso" in blocked.stderr


def test_an_app_lock_does_not_block_another_app(kelso_env):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  lock = FileLock(kelso_env.app_lockfile_path("ports-demo"))
  with lock:
    started = kelso_env.run("start", "routes-demo")
    blocked = kelso_env.run("start", "ports-demo")

  assert started.returncode == 0, started.stderr
  assert blocked.returncode == 1
  assert "locked app ports-demo" in blocked.stderr


def test_ps_does_not_need_the_app_lock(kelso_env):
  with FileLock(kelso_env.app_lockfile_path("ports-demo")):
    listed = kelso_env.run("ps")

  assert listed.returncode == 0, listed.stderr
  assert "locked" not in listed.stderr


def test_a_backup_releases_kelso_while_restic_reads(kelso_env, monkeypatch):
  from kelso.lib.restic import Restic

  assert kelso_env.run("load", "ports-demo").returncode == 0
  original = Restic.backup
  checked = []

  def during_read(self, sources, tags, *, what):
    lock = FileLock(kelso_env.kelso_lockfile_path)
    lock.acquire(timeout=0)
    lock.release()
    checked.append(tags.get("app"))
    return original(self, sources, tags, what=what)

  monkeypatch.setattr(Restic, "backup", during_read)
  taken = kelso_env.run("backup", "run", "ports-demo")
  assert taken.returncode == 0, taken.stderr
  assert checked == ["ports-demo"]


def test_a_restore_releases_kelso_while_restic_works(kelso_env, monkeypatch):
  from kelso.lib.restic import Restic

  assert kelso_env.run("load", "ports-demo").returncode == 0
  taken = kelso_env.run("backup", "run", "ports-demo")
  assert taken.returncode == 0, taken.stderr
  backup_id = taken.stdout.split("Backup ")[1].split()[0]
  free = []

  def unlocked(original, name):
    def during(self, *args, **kwargs):
      lock = FileLock(kelso_env.kelso_lockfile_path)
      lock.acquire(timeout=0)
      lock.release()
      free.append(name)
      return original(self, *args, **kwargs)

    return during

  monkeypatch.setattr(Restic, "backup", unlocked(Restic.backup, "backup"))
  monkeypatch.setattr(Restic, "restore", unlocked(Restic.restore, "restore"))
  restored = kelso_env.run("restore", "ports-demo", backup_id, "-y")
  assert restored.returncode == 0, restored.stderr
  assert free == ["restore", "backup"]


def test_a_lifecycle_verb_takes_the_app_lock_itself(kelso_env):
  from kelso.lib import lifecycle

  assert kelso_env.run("start", "ports-demo").returncode == 0
  holder = KelsoCtx(load_config_file(kelso_env.config))
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  app = ctx.resolve_app_id("ports-demo")
  with holder.app_lock(app, f"cmd {app}"), pytest.raises(ValueError) as refused:
    lifecycle.stop(app, ctx)
  assert f"Another process has locked app {app}" in str(refused.value)
  assert f"`kelso cmd {app}`" in str(refused.value)


def test_a_nested_acquire_keeps_the_outer_holder(kelso_env):
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  app_lockfile = ctx.config.app_lockfile_path("ports-demo")
  with ctx.locked("down ports-demo", "ports-demo"):
    with ctx.locked("stop ports-demo", "ports-demo"):
      assert _holder(app_lockfile)["by"] == "down ports-demo"
      assert _holder(ctx.config.kelso_lockfile_path)["by"] == "down ports-demo"
