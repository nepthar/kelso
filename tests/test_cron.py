import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from filelock import FileLock

import kelso.operations.run
from kelso.cli.cron import in_words
from kelso.cron import cron_lock_path
from kelso.daemon.api import create_app
from kelso.daemon.jobs import JobRunner
from kelso.lib import activity
from kelso.lib.config import load_config
from kelso.lib.cronexpr import CronSchedule, describe
from kelso.lib.docker import DockerTimeout
from kelso.lib.kelso import KelsoCtx, write_lock_holder
from tests.jobs import run_pending

APP = "cron-demo"

MANIFEST = """\
[app]
version      = "0.1.0"
display_name = "Cron demo"
network_mode = "open"

[run.main]
image = "alpine:latest"
cmd   = ["/bin/sh", "-c", "sleep 100"]

[commands]
hello = {{ cmd = "echo hi" }}

[cron]
{cron}
"""

EVERY_MINUTE = 'every-minute = { schedule = "* * * * *", command = "hello" }'


def ctx() -> KelsoCtx:
  return KelsoCtx(load_config())


def a_cron_app(kelso_env, cron: str = EVERY_MINUTE) -> None:
  kelso_env.write_bundle(APP, MANIFEST.format(cron=cron))


def last_ran_long_ago() -> None:
  ctx().activity_log.write(f"apps/{APP}/cron/every-minute", "2000-01-01T00:00:00Z")


def listed(kelso_env) -> list[str]:
  shown = kelso_env.run("cron")
  assert shown.returncode == 0, shown.stderr
  return [line for line in shown.stdout.splitlines() if line.startswith(APP)]


@pytest.mark.parametrize(
  "schedule, after, expected",
  [
    ("0 3 * * *", datetime(2026, 10, 2, 14, 7), datetime(2026, 10, 3, 3, 0)),
    ("*/15 * * * *", datetime(2026, 10, 2, 14, 7), datetime(2026, 10, 2, 14, 15)),
    ("30 9 * * 1-5", datetime(2026, 10, 2, 14, 7), datetime(2026, 10, 5, 9, 30)),
    ("0 12 13 * 5", datetime(2026, 10, 2, 14, 7), datetime(2026, 10, 9, 12, 0)),
    ("0 0 29 2 *", datetime(2026, 10, 2, 14, 7), datetime(2028, 2, 29, 0, 0)),
    ("0 0 * * 7", datetime(2026, 10, 2, 14, 7), datetime(2026, 10, 4, 0, 0)),
    ("0 3 * * *", datetime(2026, 10, 3, 3, 0), datetime(2026, 10, 4, 3, 0)),
  ],
)
def test_next_after(schedule, after, expected):
  assert CronSchedule.parse(schedule).next_after(after) == expected


@pytest.mark.parametrize(
  "schedule, message",
  [
    ("* * *", "needs 5 fields"),
    ("60 * * * *", "outside 0-59"),
    ("x * * * *", "not a number"),
    ("*/0 * * * *", "at least 1"),
  ],
)
def test_bad_schedules_are_refused(schedule, message):
  with pytest.raises(ValueError, match=message):
    CronSchedule.parse(schedule)


@pytest.mark.parametrize(
  "seconds, words",
  [
    (0, "due"),
    (1, "in 1 second"),
    (120, "in 120 seconds"),
    (121, "in 2 minutes"),
    (2 * 3600, "in 120 minutes"),
    (3 * 3600, "in 3 hours"),
    (3 * 86400, "in 3 days"),
    (61 * 86400, "in 2 months"),
    (3 * 365 * 86400, "in 3 years"),
  ],
)
def test_in_words_switches_units_past_two_of_the_next(seconds, words):
  assert in_words(seconds) == words


@pytest.mark.parametrize(
  "cron, message",
  [
    ('nope = { schedule = "* * * * *", command = "missing" }', "not declared"),
    ('nope = { schedule = "0 0 30 2 *", command = "hello" }', "never matches"),
    ('nope = { schedule = "* * * * *", command = "hello", args = "\'" }', "args"),
    ('nope = { schedule = "* * * * *", command = "hello", timeout = 60 }', "timeout"),
  ],
)
def test_a_cron_entry_is_checked_against_the_manifest(kelso_env, cron, message):
  a_cron_app(kelso_env, cron)
  loaded = kelso_env.run("load", APP)
  assert loaded.returncode == 1
  assert message in loaded.stderr


def test_a_stopped_apps_job_is_listed_as_skipped_and_not_run(kelso_env):
  a_cron_app(kelso_env)
  assert kelso_env.run("load", APP).returncode == 0
  last_ran_long_ago()

  [row] = listed(kelso_env)
  assert row.split() == [APP, "every-minute", "due", "(app", "stopped)"]

  ticked = kelso_env.run("cron", "tick")
  assert ticked.stdout == "No cron jobs ran.\n"
  assert activity.list_runs(ctx(), verb="cron") == []


@pytest.mark.parametrize(
  ("command", "actor"),
  [
    (("cron", "tick"), "cli"),
    (("system", "cmd", "cron-tick"), "cli"),
    (None, "kelso_ui"),
    (None, "cron"),
  ],
)
def test_a_tick_runs_a_due_job_and_records_it(kelso_env, command, actor, monkeypatch):
  import logging

  from kelso import cron

  original = cron.run_command

  def announce(*args):
    logging.getLogger("kelso.cron").info("Starting due command")
    return original(*args)

  monkeypatch.setattr(cron, "run_command", announce)
  a_cron_app(kelso_env)
  assert kelso_env.run("start", APP).returncode == 0
  last_ran_long_ago()

  if command:
    ticked = kelso_env.run(*command)
    assert ticked.returncode == 0, ticked.stderr
    assert ticked.stderr.count("Starting due command") == 1
    assert ticked.stdout == f"Ran {APP} every-minute\n"
  else:
    jobs = JobRunner()
    scheduled = actor == "cron"
    jobs.submit(
      "cron-tick", {}, started_by="kelsod" if scheduled else actor, scheduled=scheduled
    )
    run_pending(jobs)
    [job] = jobs.list()
    assert job["state"] == "done" and job["log"] is None
  assert not activity.list_runs(ctx(), verb="cron-tick")

  calls = [json.loads(line)["args"] for line in kelso_env.docker_log.open()]
  assert ["compose", "exec", "main", "/bin/sh", "-c", 'echo hi "$@"', "hello"] in calls
  [run] = activity.list_runs(ctx(), verb="cron")
  assert run["app_id"] == APP
  assert run["args"] == {"job": "every-minute", "command": "hello"}
  assert run["status"] == "ok"
  assert run["started_by"] == actor
  assert activity.read_run_log(ctx(), run["log"]).count("Starting due command") == 1

  # Ran just now, so the next run is under a minute away rather than due.
  [row] = listed(kelso_env)
  assert "second" in row


def test_a_job_never_run_counts_from_when_its_app_was_loaded(kelso_env):
  a_cron_app(kelso_env, 'nightly = { schedule = "0 3 * * *", command = "hello" }')
  assert kelso_env.run("start", APP).returncode == 0

  assert kelso_env.run("cron", "tick").stdout == "No cron jobs ran.\n"
  [row] = listed(kelso_env)
  assert row.split()[:2] == [APP, "nightly"]
  assert row.split()[2] == "in"


def test_a_tick_refuses_and_names_whoever_holds_the_cron_lock(kelso_env):
  a_cron_app(kelso_env)
  assert kelso_env.run("start", APP).returncode == 0
  last_ran_long_ago()

  path = cron_lock_path(ctx())
  with FileLock(path):
    write_lock_holder(path, "cron tick (kelsod)")
    ticked = kelso_env.run("cron", "tick")
  assert ticked.returncode == 1
  assert "A cron tick is already running" in ticked.stderr
  assert "Held by `kelso cron tick (kelsod)`" in ticked.stderr
  assert activity.list_runs(ctx(), verb="cron") == []


def test_cron_over_the_api(kelso_env):
  a_cron_app(kelso_env)
  assert kelso_env.run("start", APP).returncode == 0
  client = TestClient(create_app(JobRunner()))

  [job] = client.get("/cron").json()["cron"]
  assert job["app_id"] == APP
  assert job["job"] == "every-minute"
  assert job["command"] == "hello"
  assert job["status"] == "scheduled"
  assert job["next_at"].endswith("+00:00")

  last_ran_long_ago()
  assert kelso_env.run("cron", "tick").returncode == 0
  [run] = client.get("/activity?verb=cron").json()["activity"]
  assert run["args"]["job"] == "every-minute"


def test_a_disabled_job_is_skipped_and_enabling_does_not_push_it_back(kelso_env):
  a_cron_app(kelso_env)
  assert kelso_env.run("start", APP).returncode == 0
  last_ran_long_ago()

  disabled = kelso_env.run("cron", "disable", APP, "every-minute")
  assert disabled.returncode == 0, disabled.stderr
  assert listed(kelso_env)[0].split() == [APP, "every-minute", "disabled"]
  assert kelso_env.run("cron", "tick").stdout == "No cron jobs ran.\n"

  for _ in range(2):
    assert kelso_env.run("cron", "enable", APP, "every-minute").returncode == 0
  assert listed(kelso_env)[0].split() == [APP, "every-minute", "due"]
  assert kelso_env.run("cron", "tick").stdout == f"Ran {APP} every-minute\n"


def test_a_disabled_flag_lives_and_dies_with_the_apps_settings(kelso_env):
  a_cron_app(kelso_env)
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("cron", "disable", APP, "every-minute").returncode == 0
  assert ctx().app_store(APP).disabled_cron() == {"every-minute"}
  assert kelso_env.run("rm", "--purge", "-y", APP).returncode == 0
  assert kelso_env.run("load", APP).returncode == 0
  assert ctx().app_store(APP).disabled_cron() == set()


def test_system_cmd_runs_one_of_kelsos_own_even_when_disabled(kelso_env):
  assert kelso_env.run("cron", "disable", "host-metrics").returncode == 0
  ran = kelso_env.run("system", "cmd", "host-metrics")
  assert ran.returncode == 0, ran.stderr
  assert "Recorded" in ran.stderr
  [run] = activity.list_runs(ctx(), verb="host-metrics")
  assert run["started_by"] == "cli"
  assert kelso_env.run("system", "cmd", "nope").returncode != 0


def test_an_apps_commands_say_when_cron_runs_them(kelso_env):
  a_cron_app(kelso_env, 'nightly = { schedule = "0 3 * * *", command = "hello" }')
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("cron", "disable", APP, "nightly").returncode == 0
  client = TestClient(create_app(JobRunner()))
  [command] = client.get(f"/apps/{APP}").json()["commands"]
  assert command["cron"] == [
    {
      "job": "nightly",
      "schedule": "0 3 * * *",
      "every": "daily at 03:00",
      "enabled": False,
    }
  ]


@pytest.mark.parametrize(
  "schedule, words",
  [
    ("* * * * *", "every minute"),
    ("*/5 * * * *", "every 5 min"),
    ("0 * * * *", "hourly"),
    ("15 * * * *", "hourly at :15"),
    ("0 */2 * * *", "every 2 hours"),
    ("30 3 * * *", "daily at 03:30"),
    ("0 9 * * 1", "Mons at 09:00"),
    ("0 0 1 * *", "0 0 1 * *"),
    ("0 9 * * 1-5", "0 9 * * 1-5"),
  ],
)
def test_schedules_in_words(schedule, words):
  assert describe(schedule) == words


def test_cron_names_what_it_does_not_know(kelso_env):
  a_cron_app(kelso_env)
  assert kelso_env.run("load", APP).returncode == 0
  missing = kelso_env.run("cron", "disable", APP, "nope")
  assert "has no cron job 'nope'; its cron jobs: every-minute" in missing.stderr
  builtin = kelso_env.run("cron", "enable", "nope")
  assert "is not one of kelso's own jobs" in builtin.stderr
  assert "`kelso cron enable APP JOB`" in builtin.stderr


def test_kelsod_submits_its_own_jobs_when_due_and_enabled(kelso_env):
  assert kelso_env.run("cron", "disable", "host-metrics").returncode == 0
  shown = kelso_env.run("cron").stdout.splitlines()
  assert ["host-metrics", "disabled"] in [line.split() for line in shown]
  assert ["cron-tick", "every", "5", "min"] in [line.split() for line in shown]

  jobs = JobRunner()
  jobs.scheduler.submit_due(ctx())
  submitted = {j["verb"] for j in jobs.list()}
  assert submitted == {
    "cron-tick",
    "volume-metrics",
    "metrics-rollup",
    "image-check",
  }
  [row] = [b for b in jobs.builtins(ctx()) if b["verb"] == "host-metrics"]
  assert row["enabled"] is False and row["next_at"] is None

  assert kelso_env.run("cron", "enable", "host-metrics").returncode == 0
  jobs.scheduler.submit_due(ctx())
  assert [j["verb"] for j in jobs.list()].count("host-metrics") == 1
  assert len(jobs.list()) == 5


def test_kelsod_can_start_with_its_own_jobs_counted_as_just_run(kelso_env):
  jobs = JobRunner(startup_jobs=False)
  jobs.scheduler.submit_due(ctx())
  assert jobs.list() == []
  assert all(b["next_at"] for b in jobs.builtins(ctx()) if b["schedule"])


def test_scheduler_isolates_a_failing_submission(kelso_env):
  from kelso.daemon.scheduler import Scheduler

  seen: list[str] = []

  def submit(verb: str) -> None:
    seen.append(verb)
    if len(seen) == 1:
      raise RuntimeError("queue full")

  Scheduler(submit, startup_jobs=True).submit_due(ctx())
  assert set(seen) == {
    "cron-tick",
    "host-metrics",
    "volume-metrics",
    "metrics-rollup",
    "image-check",
  }


def test_scheduled_backups_have_one_switch(kelso_env):
  refused = kelso_env.run("cron", "disable", "scheduled-backup")
  assert refused.returncode == 1
  assert "[backup] in config.toml" in refused.stderr


def test_enabling_and_disabling_over_the_api(kelso_env):
  a_cron_app(kelso_env)
  assert kelso_env.run("start", APP).returncode == 0
  jobs = JobRunner()
  client = TestClient(create_app(jobs))

  off = client.post(f"/cron/{APP}/every-minute", json={"enabled": False})
  assert off.status_code == 200, off.text
  assert client.get("/cron").json()["cron"][0]["status"] == "disabled"
  refused = client.post(f"/cron/{APP}/nope", json={"enabled": False})
  assert "its cron jobs: every-minute" in refused.json()["error"]

  assert client.post("/builtins/image-check", json={"enabled": False}).is_success
  [row] = [
    b for b in client.get("/builtins").json()["builtins"] if b["verb"] == "image-check"
  ]
  assert row["enabled"] is False
  assert client.post("/builtins/nope", json={"enabled": False}).status_code == 400
  backup = client.post("/builtins/scheduled-backup", json={"enabled": False})
  assert backup.status_code == 400


def still_running(monkeypatch) -> list:
  waited = []
  real = kelso.operations.run.docker_run_command

  def docker(args, **kwargs):
    if args[:2] not in (["compose", "exec"], ["compose", "run"]):
      return real(args, **kwargs)
    waited.append(kwargs.get("timeout"))
    raise DockerTimeout(f"docker {' '.join(args)} was still running")

  monkeypatch.setattr(kelso.operations.run, "docker_run_command", docker)
  return waited


def test_a_command_detaches_after_five_minutes(kelso_env, monkeypatch):
  a_cron_app(kelso_env)
  assert kelso_env.run("start", APP).returncode == 0
  waited = still_running(monkeypatch)

  ran = kelso_env.run("cmd", APP, "hello")

  assert waited == [300]
  assert ran.returncode == 0, ran.stderr
  assert "[kelso] detaching from running activity after 5 minutes" in ran.stderr
  [run, *_] = activity.list_runs(ctx())
  assert (run["verb"], run["status"]) == ("cmd", "detached")
  log = activity.read_run_log(ctx(), run["log"])
  assert (
    "\n[kelso] detaching from running activity after 5 minutes\n# — detached" in log
  )
  assert kelso_env.run("stop", APP).returncode == 0


def test_a_cron_job_that_runs_on_is_recorded_as_detached(kelso_env, monkeypatch):
  a_cron_app(kelso_env)
  assert kelso_env.run("start", APP).returncode == 0
  last_ran_long_ago()
  still_running(monkeypatch)

  assert kelso_env.run("cron", "tick").returncode == 0

  [run] = activity.list_runs(ctx(), verb="cron")
  assert run["status"] == "detached"


def test_a_command_takes_no_timeout(kelso_env):
  a_cron_app(kelso_env)
  manifest = kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"
  manifest.write_text(
    manifest.read_text().replace(
      'hello = { cmd = "echo hi" }', 'hello = { cmd = "echo hi", timeout = 60 }'
    )
  )
  refused = kelso_env.run("load", APP)
  assert refused.returncode == 1
  assert "timeout" in refused.stderr
