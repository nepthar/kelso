import logging
import subprocess
import tempfile
from pathlib import Path

import pytest

from kelso.daemon import server
from kelso.lib import service


def test_claim_socket_path_refuses_paths_over_os_limit(tmp_path):
  too_long = tmp_path / ("a" * (server.MAX_SOCKET_PATH + 1))
  with pytest.raises(RuntimeError, match="over the 104-byte limit"):
    server._claim_socket_path(too_long)


def test_bind_unix_sets_mode_cleans_stale_and_refuses_live_listener():
  with tempfile.TemporaryDirectory(dir="/tmp", prefix="k-") as base:
    sock_dir = Path(base) / "conn"
    path = sock_dir / "k.sock"

    live = server._bind_unix(path)
    try:
      assert sock_dir.stat().st_mode & 0o777 == 0o750
      assert path.stat().st_mode & 0o777 == server.SOCKET_MODE
      with pytest.raises(RuntimeError, match="already listening"):
        server._claim_socket_path(path)
    finally:
      live.close()

    # Closed listener leaves a stale socket file; binding again replaces it.
    assert path.exists()
    rebound = server._bind_unix(path)
    try:
      assert path.stat().st_mode & 0o777 == server.SOCKET_MODE
    finally:
      rebound.close()
      path.unlink(missing_ok=True)


def test_bind_tcp_warns_only_off_loopback(caplog):
  with caplog.at_level(logging.WARNING, logger="kelsod"):
    loop = server._bind_tcp("127.0.0.1", 0)
    loop.close()
  assert "NOT loopback" not in caplog.text

  caplog.clear()
  with caplog.at_level(logging.WARNING, logger="kelsod"):
    wide = server._bind_tcp("0.0.0.0", 0, "sign-in API")
    wide.close()
  assert "NOT loopback" in caplog.text and "sign-in API" in caplog.text


def test_unit_root_parses_environment_line():
  unit = service.UNIT_TEMPLATE.format(
    user="alice", kelsod="/usr/local/bin/kelsod", root="/srv/kelso"
  )
  assert service._unit_root(unit) == "/srv/kelso"
  assert service._unit_root("[Service]\nUser=alice\n") is None


def test_write_unit_refuses_other_root_and_writes_same_root(tmp_path, monkeypatch):
  unit_path = tmp_path / "kelsod.service"
  kelsod = tmp_path / "kelsod"
  kelsod.write_text("")
  monkeypatch.setattr(service, "UNIT_PATH", unit_path)
  monkeypatch.setattr(service, "kelsod_path", lambda: kelsod)

  written: list[tuple[tuple[str, ...], str]] = []

  def fake_run(command, **kwargs):
    written.append((tuple(command), Path(command[4]).read_text()))
    return subprocess.CompletedProcess(command, 0, "", "")

  monkeypatch.setattr(service.subprocess, "run", fake_run)

  root = tmp_path / "kelso-a"
  assert service.write_unit(root) == unit_path
  [(cmd, content)] = written
  assert cmd[:3] == ("sudo", "install", "-m") and cmd[-1] == str(unit_path)
  assert f'ExecStart="{kelsod}"' in content
  assert f'Environment="KELSO_ROOT={root}"' in content

  unit_path.write_text(content)
  # Same root is allowed (upgrade / re-run).
  service.write_unit(root)
  assert len(written) == 2

  # Different root is refused before calling sudo.
  other = tmp_path / "kelso-b"
  with pytest.raises(RuntimeError, match=f"already runs kelsod for {root}"):
    service.write_unit(other)
  assert len(written) == 2


def test_write_unit_reports_sudo_failure(tmp_path, monkeypatch):
  monkeypatch.setattr(service, "UNIT_PATH", tmp_path / "kelsod.service")
  monkeypatch.setattr(service, "kelsod_path", lambda: tmp_path / "kelsod")
  monkeypatch.setattr(
    service.subprocess,
    "run",
    lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "permission denied"),
  )
  with pytest.raises(RuntimeError, match="permission denied"):
    service.write_unit(tmp_path / "kelso")


def test_activate_names_only_remaining_commands_on_failure(monkeypatch):
  calls: list[tuple[str, ...]] = []

  def fake_run(command, **kwargs):
    calls.append(tuple(command))
    code = 1 if "enable" in command else 0
    return subprocess.CompletedProcess(command, code, "", "systemctl failed")

  monkeypatch.setattr(service.subprocess, "run", fake_run)
  with pytest.raises(RuntimeError) as raised:
    service.activate()
  msg = str(raised.value)
  assert "daemon-reload" not in msg.split("finish with:")[1]
  assert "systemctl enable kelsod.service" in msg
  assert "systemctl restart kelsod.service" in msg
  assert len(calls) == 2


def test_kelsod_path_prefers_sibling_then_path_then_refuses(tmp_path, monkeypatch):
  fake_py = tmp_path / "bin" / "python"
  fake_py.parent.mkdir()
  fake_py.write_text("")
  monkeypatch.setattr(service.sys, "executable", str(fake_py))

  sibling = fake_py.parent / "kelsod"
  sibling.write_text("")
  assert service.kelsod_path() == sibling

  sibling.unlink()
  monkeypatch.setattr(service.shutil, "which", lambda name: "/opt/bin/kelsod")
  assert service.kelsod_path() == Path("/opt/bin/kelsod")

  monkeypatch.setattr(service.shutil, "which", lambda name: None)
  with pytest.raises(RuntimeError, match="not installed next to kelso"):
    service.kelsod_path()
