import json
from pathlib import Path

import pytest

from kelso.lib.config import load_config_file
from kelso.lib.groups import listed
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown
from kelso.lib.manifest import ConfigError
from tests.test_spec import spec_of


@pytest.fixture(autouse=True)
def no_settle(monkeypatch):
  monkeypatch.setattr(updown, "SETTLE", 0)


def _compose(kelso_env, verb: str) -> list[str]:
  calls = [json.loads(line) for line in kelso_env.docker_log.read_text().splitlines()]
  return [Path(c["cwd"]).name for c in calls if c["args"][:2] == ["compose", verb]]


def _ctx(kelso_env) -> KelsoCtx:
  return KelsoCtx(load_config_file(kelso_env.config))


def _stems(apps) -> list[str]:
  return [app.stem for app in apps]


@pytest.fixture
def two(kelso_env):
  for app in ("ports-demo", "routes-demo"):
    assert kelso_env.run("load", app).returncode == 0
  assert kelso_env.run("config", "routes-demo", "run_group=network").returncode == 0
  return kelso_env


def test_the_manifest_sets_run_group_on_app(tmp_path):
  manifest = """\
[app]
version = "1"
network_mode = "open"
run_group = "{}"

[run.main]
image = "alpine"
"""
  spec = spec_of(tmp_path, manifest.format("network"))
  assert spec.run_group == "network"
  assert spec.config["run_group"].default == "network"


def test_the_manifest_refuses_a_run_group_that_does_not_exist(tmp_path):
  with pytest.raises(ConfigError, match="run_group"):
    spec_of(
      tmp_path,
      '[app]\nversion = "1"\nnetwork_mode = "open"\nrun_group = "4"\n'
      '[run.main]\nimage = "alpine"\n',
    )


def _list(env, which: str) -> list[str]:
  result = env.run("list", which)
  assert result.returncode == 0, result.stderr
  return [line.rsplit(".", 1)[-1] for line in result.stdout.splitlines()]


def test_list_prints_the_ids_that_match_and_nothing_else(two):
  assert two.run("start", "routes-demo").returncode == 0

  assert two.run("list").stdout == two.run("list", "all").stdout
  assert _list(two, "all") == ["ports-demo", "routes-demo"]
  assert _list(two, "apps") == ["ports-demo"]
  assert _list(two, "services") == ["routes-demo"]
  assert _list(two, "network") == ["routes-demo"]
  assert _list(two, "running") == ["routes-demo"]
  assert _list(two, "down") == ["ports-demo"]
  assert _list(two, "stopped") == _list(two, "dev") == _list(two, "failed") == []
  assert two.run("list", "nope").returncode == 2


def test_list_tells_stopped_from_down(two):
  assert two.run("up").returncode == 0
  assert two.run("stop", "ports-demo").returncode == 0
  assert two.run("down").returncode == 0

  assert _list(two, "stopped") == ["ports-demo"]
  assert _list(two, "down") == ["routes-demo"]


def test_a_running_app_with_changed_config_needs_a_restart(two):
  assert two.run("start", "ports-demo").returncode == 0
  assert listed(_ctx(two), "needs_restart") == []

  assert two.run("config", "ports-demo", "run_group=late_app").returncode == 0

  assert _list(two, "needs_restart") == ["ports-demo"]
  assert _list(two, "attention") == ["ports-demo"]


def test_the_admin_api_says_which_lists_an_app_is_in(two):
  from kelso.lib.views import apps_view

  assert two.run("start", "routes-demo").returncode == 0

  lists = {a["app_id"].rsplit(".", 1)[-1]: a["lists"] for a in apps_view(_ctx(two))}

  assert lists == {
    "ports-demo": ["all", "apps", "down"],
    "routes-demo": ["all", "services", "running", "network"],
  }


def test_status_takes_what_list_prints(two):
  ids = two.run("list", "all").stdout.split()

  result = two.run("status", *ids)

  assert result.returncode == 0, result.stderr
  assert all(app in result.stdout for app in ids)
  as_json = two.run("status", "--json", *ids)
  assert [json.loads(line)["app"] for line in as_json.stdout.splitlines()] == ids


def test_update_all_with_nothing_to_update_says_so(two):
  result = two.run("update", "--all")

  assert result.returncode == 0, result.stderr
  assert result.stdout == "Nothing to update.\n"
  assert two.run("update").returncode == 1
  assert two.run("update", "--all", "ports-demo").returncode == 1


def test_start_and_stop_take_several_names_in_run_group_order(two):
  started = two.run("start", "ports-demo", "routes-demo")
  assert started.returncode == 0, started.stderr
  assert _compose(two, "up") == ["routes-demo", "ports-demo"]

  stopped = two.run("stop", "routes-demo", "ports-demo")
  assert stopped.returncode == 0, stopped.stderr
  assert _compose(two, "down") == ["ports-demo", "routes-demo"]


def test_restart_takes_several_names(two):
  assert two.run("up").returncode == 0

  restarted = two.run("restart", "ports-demo", "routes-demo")

  assert restarted.returncode == 0, restarted.stderr
  assert restarted.stdout.count("Restarted ") == 2
  assert _compose(two, "up")[-2:] == ["routes-demo", "ports-demo"]


def test_ps_says_stopped_only_for_an_app_stopped_by_name(two):
  assert two.run("up").returncode == 0
  assert two.run("stop", "ports-demo").returncode == 0
  assert two.run("down").returncode == 0

  rows = {
    line.split()[0].rsplit(".", 1)[-1]: line.split()[1]
    for line in two.run("ps", "-a").stdout.splitlines()[2:]
  }

  assert rows == {"ports-demo": "stopped", "routes-demo": "down"}


def test_a_batch_goes_on_past_an_app_that_fails_and_exits_1(two):
  result = two.run("stop", "ports-demo", "basic-features")

  assert result.returncode == 1
  assert "basic-features: App" in result.stderr
  assert "1 of 2 apps failed" in result.stderr
  assert _compose(two, "down") == ["ports-demo"]


def test_one_app_that_fails_says_so_plainly(two):
  result = two.run("stop", "basic-features")

  assert result.returncode == 1
  assert "apps failed" not in result.stderr


def test_reload_loads_again_from_the_recorded_source(two):
  assert two.run("start", "ports-demo").returncode == 0

  result = two.run("reload", "ports-demo", "routes-demo")

  assert result.returncode == 0, result.stderr
  assert result.stdout.count("Reloaded ") == 2
  assert result.stdout.count("Restarted ") == 1
  assert _compose(two, "up") == ["ports-demo", "ports-demo"]


def test_reload_refuses_an_app_that_is_not_loaded(two):
  result = two.run("reload", "ports-demo", "basic-features")

  assert result.returncode == 1
  assert "is not loaded; run `kelso load " in result.stderr
  assert "Reloaded" not in result.stdout


def test_ps_leaves_services_out_and_says_so(two):
  assert two.run("start", "routes-demo").returncode == 0

  ps = two.run("ps")

  assert "ports-demo" in ps.stdout
  assert "routes-demo" not in ps.stdout
  assert "1 service not listed, all running. `kelso ps -a`" in ps.stderr


def test_ps_calls_out_a_service_that_is_not_running(two):
  ps = two.run("ps")

  assert "Warning: 1 service not listed, and " in ps.stderr
  assert "routes-demo is down" in ps.stderr


def test_ps_a_lists_services_too(two):
  everything = two.run("ps", "-a")

  assert "routes-demo" in everything.stdout
  assert "ports-demo" in everything.stdout
  assert "not listed" not in everything.stderr
