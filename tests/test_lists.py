import json
import re
from pathlib import Path

import pytest

from kelso.lib.config import load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown
from kelso.lib.lists import listed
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
  assert spec.config["run_group"].default == "network"


def test_the_manifest_refuses_a_run_group_that_does_not_exist(tmp_path):
  with pytest.raises(ConfigError, match="run_group"):
    spec_of(
      tmp_path,
      '[app]\nversion = "1"\nnetwork_mode = "open"\nrun_group = "4"\n'
      '[run.main]\nimage = "alpine"\n',
    )


MANIFEST = """\
[app]
version = "1"
network_mode = "open"
run_group = "{run_group}"

[config]
{config}

[run.main]
image = "alpine"
"""


def _bundle(env, app: str, run_group: str = "app", config: str = "") -> None:
  bundle = env.local_repo / f"{app}.klso"
  bundle.mkdir(exist_ok=True)
  (bundle / "manifest.toml").write_text(
    MANIFEST.format(run_group=run_group, config=config)
  )


def _ps(env) -> dict[str, str]:
  rows = [re.split(r"\s{2,}", line) for line in env.run("ps", "-a").stdout.splitlines()]
  return {row[0].rsplit(".", 1)[-1]: row[1] for row in rows[2:]}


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

  assert _ps(two) == {"ports-demo": "stopped", "routes-demo": "down"}


def test_a_batch_goes_on_past_an_app_that_fails_and_exits_1(two):
  _bundle(two, "aa-unset", config="hostname = {}")

  result = two.run("start", "aa-unset", "ports-demo")

  assert result.returncode == 1
  assert "aa-unset: " in result.stderr
  assert "1 of 2 apps failed" in result.stderr
  assert _compose(two, "up") == ["ports-demo"]


@pytest.mark.parametrize("verb", ["stop", "restart", "reload"])
def test_a_batch_touches_nothing_when_one_app_is_not_loaded(two, verb):
  assert two.run("start", "ports-demo").returncode == 0
  before = two.docker_log.read_text()

  result = two.run(verb, "ports-demo", "basic-features")

  assert result.returncode == 1
  assert "basic-features is not loaded" in result.stderr
  assert "apps failed" not in result.stderr
  assert two.docker_log.read_text().count("compose") == before.count("compose")


def test_status_prints_nothing_when_one_name_is_wrong(two):
  result = two.run("status", "--json", "ports-demo", "no-such-app")

  assert result.returncode == 1
  assert result.stdout == ""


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


def test_a_reload_takes_the_manifests_new_run_group(kelso_env):
  _bundle(kelso_env, "grouped", "network")
  assert kelso_env.run("load", "grouped").returncode == 0
  assert _list(kelso_env, "network") == ["grouped"]

  _bundle(kelso_env, "grouped", "late_app")
  assert kelso_env.run("reload", "grouped").returncode == 0

  assert _list(kelso_env, "network") == []
  assert _list(kelso_env, "apps") == ["grouped"]


def test_the_operators_run_group_outlasts_a_reload(kelso_env):
  _bundle(kelso_env, "grouped", "network")
  assert kelso_env.run("load", "grouped").returncode == 0
  assert kelso_env.run("config", "grouped", "run_group=early_app").returncode == 0

  _bundle(kelso_env, "grouped", "late_app")
  assert kelso_env.run("reload", "grouped").returncode == 0

  assert _list(kelso_env, "apps") == ["grouped"]
  assert (
    _ctx(kelso_env).app_store("grouped").stored_config("run_group").value == "early_app"
  )


def test_start_orders_a_bundle_not_yet_loaded_by_its_own_run_group(kelso_env):
  _bundle(kelso_env, "zz-gateway", "network")

  started = kelso_env.run("start", "ports-demo", "zz-gateway")

  assert started.returncode == 0, started.stderr
  assert _compose(kelso_env, "up") == ["zz-gateway", "ports-demo"]


def test_a_stored_run_group_that_does_not_exist_blocks_the_start(kelso_env):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  _ctx(kelso_env).app_store("ports-demo").set_config("run_group", False, "4")

  started = kelso_env.run("start", "ports-demo")

  assert started.returncode == 1
  assert "kelso config ports-demo run_group=<value>" in started.stderr
  assert _compose(kelso_env, "up") == []
  assert _list(kelso_env, "needs_config") == ["ports-demo"]
  assert _list(kelso_env, "apps") == ["ports-demo"], "ordered as its manifest says"


def _fail_compose_up(monkeypatch):
  from kelso.lib.docker import DockerError
  from kelso.lib.lifecycle import run

  real = run.docker_run_command

  def docker(cmd, **kwargs):
    if cmd[:2] == ["compose", "up"]:
      raise DockerError(cmd, 1, "no such image")
    return real(cmd, **kwargs)

  monkeypatch.setattr(run, "docker_run_command", docker)


def test_a_start_that_fails_marks_the_app_failed_until_one_works(two, monkeypatch):
  with monkeypatch.context() as broken:
    _fail_compose_up(broken)
    assert two.run("up").returncode == 1

  assert _list(two, "failed") == ["ports-demo", "routes-demo"]
  assert _list(two, "attention") == ["ports-demo", "routes-demo"]
  assert _ps(two) == {"ports-demo": "failed", "routes-demo": "failed"}

  assert two.run("start", "ports-demo").returncode == 0

  assert _list(two, "failed") == ["routes-demo"]


@pytest.mark.parametrize("clear", [("stop",), ("unload", "--yes")])
def test_a_stop_or_an_unload_clears_failed(two, monkeypatch, clear):
  with monkeypatch.context() as broken:
    _fail_compose_up(broken)
    assert two.run("start", "ports-demo").returncode == 1
  assert _list(two, "failed") == ["ports-demo"]

  assert two.run(*clear, "ports-demo").returncode == 0
  assert two.run("load", "ports-demo").returncode == 0

  assert _list(two, "failed") == []


def test_a_start_refused_before_it_is_tried_is_not_a_failure(kelso_env):
  _bundle(kelso_env, "unset", config="hostname = {}")

  assert kelso_env.run("start", "unset").returncode == 1

  assert _list(kelso_env, "failed") == []
  assert _ps(kelso_env)["unset"] == "down"


def test_an_app_nobody_tried_to_start_is_down_not_failed(two):
  assert two.run("up").returncode == 0
  # A reboot: the containers are gone, and only the services come back.
  two.docker_state.unlink()
  assert two.run("up", "services").returncode == 0

  assert _list(two, "failed") == []
  assert _ps(two) == {"ports-demo": "down", "routes-demo": "running"}


UNITS = {
  "svc": '[run.main]\nimage = "alpine"\n',
  "pair": '[run.main]\nimage = "alpine"\n[run.db]\nimage = "alpine"\n',
  "job": '[run.main]\nimage = "alpine"\nrestart = "no"\n',
  "built": '[run.main]\nimage = "alpine"\n[run.build]\nimage = "alpine"\n'
  'restart = "no"\n',
}


def _app(env, name: str, version: str = "1") -> None:
  bundle = env.local_repo / f"{name}.klso"
  bundle.mkdir(exist_ok=True)
  (bundle / "manifest.toml").write_text(
    f'[app]\nversion = "{version}"\nnetwork_mode = "open"\n{UNITS[name]}'
  )


def _ok(result) -> None:
  assert result.returncode == 0, result.stderr


def _units(env, app: str, *units: tuple[str, str, str]) -> None:
  env.set_containers(
    [
      {"app_id": app, "run_unit": unit, "id": unit, "state": state, "status": status}
      for unit, state, status in units
    ]
  )


def _stopped_through_a_reboot(env, app, monkeypatch):
  _ok(env.run("start", app))
  _ok(env.run("stop", app))
  _ok(env.run("up"))


def _down(env, app, monkeypatch):
  _ok(env.run("start", app))
  _ok(env.run("down"))


def _down_then_up(env, app, monkeypatch):
  _down(env, app, monkeypatch)
  _ok(env.run("up"))


def _failed_start(env, app, monkeypatch):
  with monkeypatch.context() as patch:
    _fail_compose_up(patch)
    assert env.run("start", app).returncode == 1


def _stopped_then_failed_start(env, app, monkeypatch):
  _ok(env.run("start", app))
  _ok(env.run("stop", app))
  _failed_start(env, app, monkeypatch)


def _failed_update(env, app, monkeypatch):
  import importlib

  update = importlib.import_module("kelso.lib.lifecycle.update")

  def broken(*args, **kwargs):
    raise RuntimeError("disk full")

  _ok(env.run("start", app))
  _app(env, "svc", version="2")
  with monkeypatch.context() as patch:
    patch.setattr(update, "load", broken)
    assert env.run("update", app, "--no-backup").returncode == 1
  _ok(env.run("up"))


def _shut_down_cleanly(env, app, monkeypatch):
  _ok(env.run("start", app))
  _units(env, app, ("main", "exited", "Exited (0) 1 minute ago"))


def _crashed(env, app, monkeypatch):
  _ok(env.run("start", app))
  _units(env, app, ("main", "exited", "Exited (137) 1 minute ago"))


def _partly_running(env, app, monkeypatch):
  _ok(env.run("start", app))
  _units(
    env, app, ("main", "running", "Up 1 minute"), ("db", "exited", "Exited (1) 1s")
  )


def _config_while_stopped(env, app, monkeypatch):
  _ok(env.run("start", app))
  _ok(env.run("stop", app))
  _ok(env.run("config", app, "run_group=late_app"))


def _new_source_and_config(env, app, monkeypatch):
  _ok(env.run("start", app))
  _ok(env.run("config", app, "run_group=late_app"))
  _app(env, "svc", version="2")


@pytest.mark.parametrize(
  ("name", "arrange", "ps", "status", "lists", "doctor"),
  [
    ("svc", _stopped_through_a_reboot, "stopped", "stopped", ["stopped"], None),
    ("svc", _down, "down", "down", ["down"], None),
    ("svc", _down_then_up, "running", "ok", ["running"], None),
    (
      "svc",
      _failed_start,
      "failed",
      "failed",
      ["attention", "down", "failed"],
      "its last start failed",
    ),
    (
      "svc",
      _stopped_then_failed_start,
      "failed",
      "failed",
      ["stopped", "attention", "failed"],
      "its last start failed",
    ),
    (
      "svc",
      _failed_update,
      "failed",
      "failed",
      ["stopped", "attention", "failed", "updateable", "needs_reload"],
      "its last update failed and left it stopped",
    ),
    (
      "svc",
      _shut_down_cleanly,
      "down",
      "down",
      ["attention", "down", "exited"],
      "its units exited outside kelso",
    ),
    (
      "svc",
      _crashed,
      "failed",
      "failed",
      ["attention", "down", "failed"],
      "a unit exited with an error",
    ),
    ("job", _shut_down_cleanly, "finished", "finished", ["down"], None),
    (
      "pair",
      _partly_running,
      "running (degraded)",
      "degraded",
      ["running", "attention", "failed"],
      "unhealthy or partly down",
    ),
    ("svc", _config_while_stopped, "stopped", "stopped", ["stopped"], None),
    (
      "svc",
      _new_source_and_config,
      "running",
      "ok",
      ["running", "attention", "updateable", "needs_restart", "needs_reload"],
      None,
    ),
  ],
)
def test_every_caller_reads_the_same_app_state(
  kelso_env, monkeypatch, name, arrange, ps, status, lists, doctor
):
  from kelso.lib.doctor import diagnose
  from kelso.lib.views import apps_view

  _app(kelso_env, name)
  _ok(kelso_env.run("load", name))
  app = kelso_env.run("list", "all").stdout.strip()

  arrange(kelso_env, app, monkeypatch)

  ctx = _ctx(kelso_env)
  expected = ["all", "apps", *lists]
  [view] = apps_view(ctx)
  assert (view["status"], view["lists"]) == (status, expected)
  as_json = json.loads(kelso_env.run("status", "--json", app).stdout)
  assert (as_json["status"], as_json["lists"]) == (status, expected)
  assert _ps(kelso_env) == {name: ps}
  found = [f.message for f in diagnose(ctx).problems if f.subject == app]
  assert [m for m in found if doctor and m.startswith(doctor)] == found[:1]
  assert bool(found) == bool(doctor)


UP = ("running", "Up 1 minute")
DONE = ("exited", "Exited (0) 1 minute ago")


@pytest.mark.parametrize(
  ("name", "units", "counts"),
  [
    ("built", {"main": UP, "build": DONE}, (1, 1)),
    ("built", {"main": UP, "build": ("exited", "Exited (1) 1 minute ago")}, (1, 2)),
    ("built", {"main": UP, "build": ("running", "Up 1 second")}, (2, 2)),
    ("job", {"main": DONE}, (0, 0)),
  ],
)
def test_a_finished_one_shot_is_left_out_of_the_counts(kelso_env, name, units, counts):
  from kelso.lib.views import apps_view

  _app(kelso_env, name)
  _ok(kelso_env.run("start", name))
  app = kelso_env.run("list", "all").stdout.strip()
  _units(kelso_env, app, *((unit, *state) for unit, state in units.items()))

  [view] = apps_view(_ctx(kelso_env))
  running, total = counts
  assert view["containers"] == view["run_units"] == {"running": running, "total": total}
  count = f" {running}/{total}" if total else ""
  row = rf"^{app}\s+{view['status']}{count}\s"
  assert re.search(row, kelso_env.run("status").stdout, re.M)
  one = kelso_env.run("status", app).stdout
  assert (f", {running}/{total} containers" in one) == bool(total)
