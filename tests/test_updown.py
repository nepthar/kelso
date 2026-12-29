import json
from pathlib import Path

import pytest

from kelso.lib.config import load_config_file
from kelso.lib.docker import KelsoRunUnitStatus
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown


@pytest.fixture(autouse=True)
def no_settle(monkeypatch):
  monkeypatch.setattr(updown, "SETTLE", 0)


def _compose(kelso_env, verb: str) -> list[str]:
  calls = [json.loads(line) for line in kelso_env.docker_log.read_text().splitlines()]
  return [Path(c["cwd"]).name for c in calls if c["args"][:2] == ["compose", verb]]


def _load(kelso_env, *apps):
  for app in apps:
    assert kelso_env.run("load", app).returncode == 0


def test_up_starts_each_run_group_before_the_next(kelso_env):
  _load(kelso_env, "ports-demo", "routes-demo")
  set_ = kelso_env.run("config", "routes-demo", "run_group=network")
  assert set_.returncode == 0, set_.stderr

  up = kelso_env.run("up")

  assert up.returncode == 0, up.stderr
  assert _compose(kelso_env, "up") == ["routes-demo", "ports-demo"]
  assert up.stderr.index("Starting run_group network") < (
    up.stderr.index("Starting run_group app")
  )


def test_down_stops_in_reverse_and_up_brings_it_back(kelso_env):
  _load(kelso_env, "ports-demo", "routes-demo")
  kelso_env.run("config", "routes-demo", "run_group=network")
  assert kelso_env.run("up").returncode == 0

  down = kelso_env.run("down")

  assert down.returncode == 0, down.stderr
  assert _compose(kelso_env, "down") == ["ports-demo", "routes-demo"]
  assert kelso_env.run("up").returncode == 0
  assert _compose(kelso_env, "up") == ["routes-demo", "ports-demo"] * 2


def test_up_services_and_down_apps_each_go_one_way(kelso_env):
  _load(kelso_env, "ports-demo", "routes-demo")
  kelso_env.run("config", "routes-demo", "run_group=network")
  assert kelso_env.run("up").returncode == 0

  assert kelso_env.run("up", "services").returncode == 0
  assert _compose(kelso_env, "down") == [], "up never stops"
  lowered = kelso_env.run("down", "apps")
  assert lowered.returncode == 0, lowered.stderr
  assert _compose(kelso_env, "down") == ["ports-demo"]
  assert _compose(kelso_env, "up") == ["routes-demo", "ports-demo"], "down never starts"
  assert kelso_env.run("up").returncode == 0
  assert _compose(kelso_env, "up") == ["routes-demo", "ports-demo", "ports-demo"]


def test_up_services_starts_service_before_network_and_no_apps(kelso_env):
  _load(kelso_env, "ports-demo", "routes-demo", "net.klso.basic-features")
  kelso_env.run("config", "routes-demo", "run_group=network")
  kelso_env.run("config", "ports-demo", "run_group=service")

  up = kelso_env.run("up", "services")

  assert up.returncode == 0, up.stderr
  assert _compose(kelso_env, "up") == ["ports-demo", "routes-demo"]


def test_up_and_down_take_only_services_or_apps(kelso_env):
  assert kelso_env.run("up", "network").returncode == 2


def test_up_leaves_an_app_stopped_with_kelso_stop_alone(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  assert kelso_env.run("stop", "ports-demo").returncode == 0

  up = kelso_env.run("up")

  assert up.returncode == 0, up.stderr
  assert "Skipped 1 stopped app: " in up.stderr
  assert "until you start it with `kelso start <app>`" in up.stderr
  assert _compose(kelso_env, "up") == ["ports-demo"]


def test_a_group_not_ready_in_time_is_reported_and_the_next_still_starts(kelso_env):
  _load(kelso_env, "ports-demo", "routes-demo")
  kelso_env.run("config", "routes-demo", "run_group=network")
  assert kelso_env.run("start", "routes-demo").returncode == 0
  containers = json.loads(kelso_env.docker_state.read_text())
  containers[0]["status"] = "Up 1 second (health: starting)"
  kelso_env.docker_state.write_text(json.dumps(containers))

  up = kelso_env.run("up", "--timeout", "0")

  assert up.returncode == 1
  assert "routes-demo: not ready after 0s" in up.stderr
  assert _compose(kelso_env, "up")[-1] == "ports-demo"


def test_up_and_down_leave_always_to_kelsod(kelso_env):
  _load(kelso_env, "ports-demo", "routes-demo")
  kelso_env.run("config", "routes-demo", "run_group=always")
  assert kelso_env.run("start", "routes-demo").returncode == 0

  up = kelso_env.run("up")
  down = kelso_env.run("down")

  assert up.returncode == 0, up.stderr
  assert down.returncode == 0, down.stderr
  assert "routes-demo" not in up.stderr + down.stderr
  assert _compose(kelso_env, "down") == ["ports-demo"]


def test_up_says_how_to_start_a_stopped_always_app(kelso_env):
  _load(kelso_env, "routes-demo")
  kelso_env.run("config", "routes-demo", "run_group=always")

  up = kelso_env.run("up")

  assert up.returncode == 0, up.stderr
  assert "routes-demo is in run_group always" in up.stderr
  assert "`kelso start net.klso.routes-demo`" in up.stderr or (
    "`kelso start routes-demo`" in up.stderr
  )
  assert _compose(kelso_env, "up") == []


def test_kelsods_groups_come_up_and_go_down_with_it(kelso_env):
  _load(kelso_env, "ports-demo", "routes-demo")
  kelso_env.run("config", "routes-demo", "run_group=always")
  ctx = KelsoCtx(load_config_file(kelso_env.config))

  assert updown.start_always(ctx) == []
  assert updown.stop_always(ctx) == []

  assert _compose(kelso_env, "up") == ["routes-demo"]
  assert _compose(kelso_env, "down") == ["routes-demo"]


def test_up_without_waiting_does_not_ask_docker_whether_anything_is_ready(
  kelso_env,
):
  _load(kelso_env, "routes-demo")
  kelso_env.run("config", "routes-demo", "run_group=always")
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  before = len(kelso_env.docker_log.read_text().splitlines())

  assert updown.start_always(ctx) == []

  calls = kelso_env.docker_log.read_text().splitlines()[before:]
  assert json.loads(calls[-1])["args"][:2] == ["compose", "up"]


def test_a_stop_is_kept_through_a_reload_and_cleared_by_a_start(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  assert kelso_env.run("stop", "ports-demo").returncode == 0
  assert kelso_env.run("reload", "ports-demo").returncode == 0

  assert "Skipped 1 stopped app" in kelso_env.run("up").stderr
  assert _compose(kelso_env, "up") == ["ports-demo"]

  assert kelso_env.run("start", "ports-demo").returncode == 0
  assert kelso_env.run("down").returncode == 0
  assert "Skipped" not in kelso_env.run("up").stderr
  assert _compose(kelso_env, "up") == ["ports-demo"] * 3


def test_unloading_forgets_that_an_app_was_stopped(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  assert kelso_env.run("stop", "ports-demo").returncode == 0
  assert kelso_env.run("unload", "ports-demo", "--yes").returncode == 0
  assert kelso_env.run("load", "ports-demo").returncode == 0

  assert "Skipped" not in kelso_env.run("up").stderr
  assert _compose(kelso_env, "up") == ["ports-demo"] * 2


@pytest.mark.parametrize(
  ("state", "status", "settled", "ready"),
  [
    ("running", "Up 3 seconds", False, False),
    ("running", "Up 12 seconds", True, True),
    ("running", "Up 2 seconds (healthy)", False, True),
    ("running", "Up 30 seconds (unhealthy)", True, False),
    ("exited", "Exited (0) 1 second ago", False, True),
    ("exited", "Exited (1) 1 second ago", True, False),
    ("restarting", "Restarting (1) 1 second ago", True, False),
  ],
)
def test_what_counts_as_ready(state, status, settled, ready):
  unit = KelsoRunUnitStatus("a", "main", "id", "a-main-1", state, status)
  assert updown._unit_ready(unit, settled) is ready


def test_boot_brings_back_everything_but_what_was_stopped(kelso_env):
  _load(kelso_env, "ports-demo", "routes-demo", "net.klso.basic-features")
  assert kelso_env.run("start", "ports-demo").returncode == 0
  assert kelso_env.run("start", "routes-demo").returncode == 0
  assert kelso_env.run("stop", "routes-demo").returncode == 0
  assert kelso_env.run("down").returncode == 0
  # A reboot: the containers are gone, what the operator stopped is not.
  kelso_env.docker_state.unlink(missing_ok=True)
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  before = len(_compose(kelso_env, "up"))

  updown.up(ctx)

  started = _compose(kelso_env, "up")[before:]
  assert "ports-demo" in started
  assert "routes-demo" not in started


UP = ("running", "Up 1 minute")
DONE = ("exited", "Exited (0) 1 minute ago")
FAILED = ("exited", "Exited (1) 1 minute ago")


@pytest.mark.parametrize(
  ("one_shot_only", "units", "starts"),
  [
    (False, {"main": UP, "build": DONE}, False),
    (False, {"main": UP, "build": FAILED}, True),
    (False, {"main": UP, "build": DONE, "db": DONE}, True),
    (False, {"main": UP, "build": DONE, "kproxy": DONE}, True),
    (True, {"main": DONE, "build": DONE}, True),
  ],
)
def test_up_starts_an_app_unless_it_is_running(kelso_env, one_shot_only, units, starts):
  bundle = kelso_env.local_repo / "built.klso"
  bundle.mkdir()
  once = 'restart = "no"\n'
  (bundle / "manifest.toml").write_text(
    '[app]\nversion = "1"\nnetwork_mode = "open"\n'
    f'[run.main]\nimage = "alpine"\n{once if one_shot_only else ""}'
    f'[run.build]\nimage = "alpine"\n{once}'
  )
  assert kelso_env.run("start", "built").returncode == 0
  [started] = json.loads(kelso_env.docker_state.read_text())
  kelso_env.set_containers(
    [
      {**started, "run_unit": unit, "id": unit, "state": state, "status": status}
      for unit, (state, status) in units.items()
    ]
  )
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  before = len(_compose(kelso_env, "up"))

  assert updown.up(ctx, wait=None) == []

  assert _compose(kelso_env, "up")[before:] == (["built"] if starts else [])


def test_an_app_that_cannot_start_does_not_keep_the_rest_down(kelso_env, monkeypatch):
  _load(kelso_env, "ports-demo", "routes-demo")
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  start = updown.start

  def start_or_fail(app, ctx):
    if app == "ports-demo":
      raise PermissionError(13, "Permission denied", "rules.txt")
    start(app, ctx)

  monkeypatch.setattr(updown, "start", start_or_fail)

  problems = updown.up(ctx, wait=None)

  assert len(problems) == 1 and problems[0].startswith("ports-demo: ")
  assert _compose(kelso_env, "up") == ["routes-demo"]


def test_up_skips_an_app_that_is_missing_config_without_failing(kelso_env):
  bundle = kelso_env.local_repo / "unset.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(
    '[app]\nversion = "1"\nnetwork_mode = "open"\n'
    '[config]\nhostname = {}\n[run.main]\nimage = "alpine"\n'
  )
  _load(kelso_env, "ports-demo", "unset")

  up = kelso_env.run("up")

  assert up.returncode == 0, up.stderr
  assert "Skipped 1 app that cannot start yet: unset" in up.stderr
  assert _compose(kelso_env, "up") == ["ports-demo"]
  assert kelso_env.run("list", "failed").stdout == ""


def test_a_batch_counts_a_group_not_ready_in_time_as_a_problem(kelso_env, monkeypatch):
  _load(kelso_env, "ports-demo", "routes-demo")
  kelso_env.run("config", "routes-demo", "run_group=network")
  monkeypatch.setattr(updown, "wait_ready", lambda apps, wait: apps)

  restarted = kelso_env.run("restart", "ports-demo", "routes-demo")

  assert restarted.returncode == 1
  assert "routes-demo: not ready after" in restarted.stderr
  assert "ports-demo: not ready" not in restarted.stderr, "nothing waits on the last"
  assert _compose(kelso_env, "up") == ["routes-demo", "ports-demo"]
