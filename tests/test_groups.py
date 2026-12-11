import json
from pathlib import Path

import pytest

from kelso.lib.config import load_config_file
from kelso.lib.groups import members, resolve_targets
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


def test_groups_by_run_group_and_by_state(two):
  assert two.run("start", "routes-demo").returncode == 0
  ctx = _ctx(two)

  assert _stems(members(ctx, "@all")) == ["ports-demo", "routes-demo"]
  assert _stems(members(ctx, "@apps")) == ["ports-demo"]
  assert _stems(members(ctx, "@svcs")) == ["routes-demo"]
  assert _stems(members(ctx, "@network")) == ["routes-demo"]
  assert _stems(members(ctx, "@running")) == ["routes-demo"]
  assert _stems(members(ctx, "@stopped")) == ["ports-demo"]
  assert members(ctx, "@dev") == []
  assert _stems(resolve_targets(ctx, ["@running", "routes-demo", "ports-demo"])) == [
    "ports-demo",
    "routes-demo",
  ]


def test_a_running_app_with_changed_config_is_stale(two):
  assert two.run("start", "ports-demo").returncode == 0
  assert members(_ctx(two), "@stale") == []

  assert two.run("config", "ports-demo", "run_group=late").returncode == 0

  assert _stems(members(_ctx(two), "@stale")) == ["ports-demo"]


def test_start_and_stop_take_several_names_in_run_group_order(two):
  started = two.run("start", "ports-demo", "routes-demo")
  assert started.returncode == 0, started.stderr
  assert _compose(two, "up") == ["routes-demo", "ports-demo"]

  stopped = two.run("stop", "routes-demo", "ports-demo")
  assert stopped.returncode == 0, stopped.stderr
  assert _compose(two, "down") == ["ports-demo", "routes-demo"]


@pytest.mark.parametrize(("verb", "instead"), [("start", "up"), ("stop", "down")])
def test_start_and_stop_send_a_group_to_up_and_down(two, verb, instead):
  result = two.run(verb, "ports-demo", "@apps")

  assert result.returncode == 1
  assert f"run `kelso {instead} @apps`" in result.stderr
  assert _compose(two, "up") == _compose(two, "down") == []


def test_restart_of_a_group_leaves_what_is_not_running_alone(two):
  assert two.run("start", "ports-demo").returncode == 0

  restarted = two.run("restart", "@all")

  assert restarted.returncode == 0, restarted.stderr
  assert restarted.stdout.count("Restarted ") == 1
  assert _compose(two, "up") == ["ports-demo", "ports-demo"]


def test_ps_says_stopped_only_for_an_app_stopped_by_name(two):
  assert two.run("up").returncode == 0
  assert two.run("stop", "ports-demo").returncode == 0
  assert two.run("down").returncode == 0

  rows = {
    line.split()[0].rsplit(".", 1)[-1]: line.split()[1]
    for line in two.run("ps", "@all").stdout.splitlines()[2:]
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

  result = two.run("reload", "@all")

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
  assert "1 service not listed, all running. `kelso ps @svcs`" in ps.stderr


def test_ps_calls_out_a_service_that_is_not_running(two):
  ps = two.run("ps")

  assert "Warning: 1 service not listed, and " in ps.stderr
  assert "routes-demo is down" in ps.stderr


def test_ps_lists_a_group_or_everything(two):
  svcs = two.run("ps", "@svcs")
  assert "routes-demo" in svcs.stdout
  assert "ports-demo" not in svcs.stdout
  assert "not listed" not in svcs.stderr

  everything = two.run("ps", "-a")
  assert "routes-demo" in everything.stdout
  assert "ports-demo" in everything.stdout
  assert two.run("ps", "-a", "@svcs").returncode == 1
