import json
import re
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kelso.daemon.api import API_VERSION, create_app
from kelso.jobs import JobRunner
from kelso.lib.apps import AppID
from kelso.lib.config import load_config
from kelso.lib.gateways import NoopGatewayProvider, RouteSpec
from kelso.lib.kelso import KelsoCtx
from kelso.lib.metric import record_volume_sizes

APP = "net.klso.basic-features"
# Who these tests' jobs say started them; POST /jobs requires one.
BY = "test"


def ctx() -> KelsoCtx:
  config = load_config()
  assert config is not None
  return KelsoCtx(config)


@pytest.fixture
def jobs() -> JobRunner:
  return JobRunner(ctx)


@pytest.fixture
def client(jobs: JobRunner) -> TestClient:
  return TestClient(create_app(ctx, jobs))


def read_log(job) -> str:
  assert job["log"]
  config = load_config()
  assert config is not None
  return (config.activity_root / job["log"]).read_text()


def submit(client: TestClient, jobs: JobRunner, verb: str, args: dict[str, str]):
  response = client.post("/jobs", json={"verb": verb, "args": args, "started_by": BY})
  assert response.status_code == 202, response.text
  jobs.run_pending()
  return jobs.get(response.json()["id"])


def test_a_job_records_who_started_it(kelso_env, client, jobs):
  response = client.post(
    "/jobs", json={"verb": "load", "args": {"app": APP}, "started_by": "a-script"}
  )
  assert response.json()["started_by"] == "a-script"
  response = client.post(
    "/jobs",
    json={"verb": "load", "args": {"app": APP}, "started_by": "kelso_ui"},
  )
  assert response.json()["started_by"] == "kelso_ui"
  jobs.run_pending()

  runs = client.get("/activity").json()["activity"]
  assert [run["started_by"] for run in runs] == ["kelso_ui", "a-script"]


def test_config_is_the_file_as_written(kelso_env, client):
  written = (kelso_env.root / "config.toml").read_text()
  assert written and client.get("/config").json() == {"text": written}


def test_version(kelso_env, client):
  body = client.get("/version").json()
  assert body["api"] == API_VERSION
  assert body["hostname"] == socket.gethostname()
  assert body["kelso_root"] == str(kelso_env.root)
  assert body["kelso"]
  # The root is the same answer, so a bare curl at the socket says something.
  assert client.get("/").json() == body


def test_catalog_lists_available_apps_grouped_by_source(kelso_env, client):
  catalogs = client.get("/catalog").json()["catalogs"]
  assert [c["name"] for c in catalogs] == ["local"]

  apps = {app["app_id"]: app for app in catalogs[0]["apps"]}
  assert apps[APP]["display_name"] == "Basic Features"
  assert apps[APP]["version"] == "0.1.0"
  assert apps[APP]["description"] == "Config and volumes fixture"
  assert apps[APP]["repo"] == "local"
  assert apps[APP]["configured"] == "missing"
  assert 'display_name = "Basic Features"' in apps[APP]["manifest"]
  assert "[config]" in apps[APP]["manifest"]
  assert "ports-demo" in apps
  assert "routes-demo" in apps
  assert "host-volumes" in apps
  assert apps["ports-demo"]["configured"] == "ready"
  assert "routes = { web" in apps["ports-demo"]["manifest"]
  assert apps["routes-demo"]["configured"] == "ready"


def test_catalog_reports_loaded_and_manifest_drift(kelso_env, client, jobs):
  def entry():
    catalogs = client.get("/catalog").json()["catalogs"]
    return {app["app_id"]: app for app in catalogs[0]["apps"]}[APP]

  # A catalog entry alone is not a loaded app, and nothing is loaded to
  # have drifted from.
  assert entry()["state"] == "available"
  assert entry()["manifest_stale"] is False

  assert submit(client, jobs, "load", {"app": APP})["state"] == "done"
  assert entry()["state"] == "loaded"
  assert entry()["manifest_stale"] is False

  # Editing the bundle leaves the loaded copy behind: that is the drift the
  # catalog card offers to close with a re-load.
  manifest = kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"
  manifest.write_text(
    manifest.read_text() + "\n# a comment the loaded copy has not seen\n"
  )
  assert entry()["manifest_stale"] is True

  assert submit(client, jobs, "load", {"app": APP})["state"] == "done"
  assert entry()["manifest_stale"] is False


def test_catalog_groups_a_second_repo(kelso_env, client):
  extra = kelso_env.root / "dev-apps"
  extra.mkdir()
  bundle = extra / "dev-app.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(
    '[app]\nversion = "2.0"\nnetwork_mode = "open"\ndisplay_name = "Dev App"\n'
    'description = "From a second catalog"\n'
    '[run.main]\nimage = "alpine:latest"\n'
  )
  with open(kelso_env.config, "a") as f:
    f.write(f'\n[repo.dev]\npath = "{extra}"\n')

  catalogs = {c["name"]: c["apps"] for c in client.get("/catalog").json()["catalogs"]}
  assert list(catalogs) == ["local", "dev"]
  assert APP in {app["app_id"] for app in catalogs["local"]}
  [dev] = catalogs["dev"]
  assert dev["app_id"] == "dev-app"
  assert dev["display_name"] == "Dev App"
  assert dev["version"] == "2.0"
  assert dev["description"] == "From a second catalog"
  assert dev["repo"] == "dev"
  assert dev["configured"] == "ready"
  assert 'display_name = "Dev App"' in dev["manifest"]


def test_catalog_keeps_a_broken_bundle(kelso_env, client):
  broken = kelso_env.local_repo / "broken.klso"
  broken.mkdir()
  (broken / "manifest.toml").write_text("not toml")

  apps = {
    app["app_id"]: app
    for catalog in client.get("/catalog").json()["catalogs"]
    for app in catalog["apps"]
  }
  assert apps["broken"] == {
    "app_id": "broken",
    "display_name": "",
    "version": None,
    "error": f"manifest {broken / 'manifest.toml'}: not valid TOML",
    "description": "",
    "author": "",
    "url": "",
    "repo": "local",
    "state": "available",
    "configured": None,
    "manifest": "not toml",
    "text": "not toml",
    "markdown": False,
    "manifest_stale": False,
    # A bundle that does not parse has no spec, so nothing to warn about.
    "access": [],
  }


def test_catalog_listing_does_not_create_config_stores(kelso_env, client):
  client.get("/catalog")
  assert not kelso_env.app_logtab(APP).exists()


def test_catalog_config_turns_ready_once_required_values_are_set(kelso_env, client):
  assert kelso_env.run("config", "basic-features", "admin_user=root").returncode == 0
  apps = {
    app["app_id"]: app for app in client.get("/catalog").json()["catalogs"][0]["apps"]
  }
  assert apps[APP]["configured"] == "ready"


def test_apps_lists_only_loaded(kelso_env, client):
  # Every fixture is in the catalog; none is loaded until it is loaded.
  assert client.get("/apps").json()["apps"] == []

  kelso_env.run("load", "basic-features")
  apps = client.get("/apps").json()["apps"]
  assert [app["app_id"] for app in apps] == [APP]

  app = apps[0]
  assert app["display_name"] == "Basic Features"
  assert app["status"] == "stopped"
  assert app["state"] == "loaded"
  assert app["volume_count"] == 3
  assert app["containers"] == {"running": 0, "total": 0}
  # admin_user has no default and was never set, so the app cannot start yet.
  assert app["configured"] == "missing"
  # What its card shows, so a list needs no request per app.
  assert app["description"] == "Config and volumes fixture"
  assert app["run_units"] == {"running": 0, "total": 1}
  assert [issue["problem"] for issue in app["issues"]]
  assert "volumes" not in app


def test_apps_reflects_running_containers(kelso_env, client):
  kelso_env.start("basic-features", "admin_user=root")

  app = client.get("/apps").json()["apps"][0]
  assert app["status"] == "ok"
  assert app["containers"] == {"running": 1, "total": 1}
  assert app["run_units"] == {"running": 1, "total": 1}
  assert app["configured"] == "ready"
  assert app["issues"] == []
  assert app["last_action"] == "started"


def test_app_detail(kelso_env, client):
  kelso_env.run("load", "basic-features")
  response = client.get(f"/apps/{APP}")
  assert response.status_code == 200

  body = response.json()
  assert body["description"] == "Config and volumes fixture"
  assert "[app]" in body["manifest_text"]
  assert [unit["name"] for unit in body["units"]] == ["main"]
  assert body["units"][0]["image"] == "alpine:latest"
  assert body["units"][0]["state"] is None

  volumes = {v["name"]: v for v in body["volumes"]}
  assert set(volumes) == {"config", "cache", "bin"}
  assert volumes["config"]["kind"] == "data"
  assert volumes["bin"]["readonly"] is True
  assert body["volume_bytes"] >= 0

  mounts = {v["name"]: v for v in body["units"][0]["volumes"]}
  assert mounts["config"]["path"] == "/myapp/config"
  assert mounts["config"]["desc"] == "persistent app data"
  assert mounts["cache"]["kind"] == "temp"
  assert mounts["cache"]["desc"] == ""
  assert mounts["bin"]["readonly"] is True
  assert mounts["bin"]["desc"] == "shipped binaries"

  # admin_user is the one thing standing between this app and a start.
  assert [issue["problem"] for issue in body["issues"]] == [
    "config admin_user is unset and no default specified"
  ]


def test_app_logs_returns_a_tail(kelso_env, client):
  kelso_env.start("basic-features", "admin_user=root")

  body = client.get(f"/apps/{APP}/logs").json()
  assert body["app_id"] == APP
  assert body["tail"] == 200
  assert "hello from main" in body["text"]
  tail = ["compose", "logs", "--no-color", "--timestamps", "--tail", "200"]
  assert tail in _compose_calls(kelso_env)


def test_app_logs_refuses_an_out_of_range_tail(kelso_env, client):
  kelso_env.run("load", "basic-features")
  assert client.get(f"/apps/{APP}/logs?tail=0").status_code == 400
  assert client.get(f"/apps/{APP}/logs?tail=99999").status_code == 400


def test_app_logs_for_an_unloaded_app_is_404(kelso_env, client):
  assert client.get("/apps/basic-features/logs").status_code == 404


def test_app_config_request_describes_every_field(kelso_env, client):
  kelso_env.run("load", "basic-features")

  body = client.get(f"/apps/{APP}/config-request").json()
  fields = {f["name"]: f for f in body["fields"]}
  assert fields["admin_user"]["section"] == "config"
  assert fields["log_level"]["section"] == "advanced"
  assert fields["log_level"]["default"] == "info"
  # admin_pass has `default = "auto"`: kelso generates it, nobody supplies it.
  assert fields["admin_pass"]["required"] is False
  assert body["missing"] == ["admin_user"]


def test_app_config_request_never_projects_a_secret(kelso_env, client):
  kelso_env.start("basic-features", "admin_user=root")

  body = client.get(f"/apps/{APP}/config-request").json()
  config = {f["name"]: f for f in body["fields"]}
  assert config["admin_pass"]["secret"] is True
  assert config["admin_pass"]["secret_set"] is True
  assert config["admin_pass"]["value"] is None

  # A non-secret value is shown, exactly as `kelso status APP` prints it.
  assert config["admin_user"]["secret"] is False
  assert config["admin_user"]["value"] == "root"

  # And the generated secret appears nowhere in the serialized response.
  _, secret = ctx().app_store(APP).get_config("admin_pass")
  assert secret
  assert secret not in json.dumps(body)


def test_unknown_app_is_404(kelso_env, client):
  assert client.get("/apps/nope").status_code == 404
  # Not a valid app id at all.
  assert client.get("/apps/not a name!").status_code == 404


def test_method_not_allowed(kelso_env, client):
  assert client.delete("/apps").status_code == 405
  assert client.put("/nope").status_code == 404


def test_stop_runs_as_a_job(kelso_env, client, jobs):
  kelso_env.start("basic-features", "admin_user=root")
  assert client.get("/apps").json()["apps"][0]["status"] == "ok"

  job = submit(client, jobs, "stop", {"app": "basic-features"})
  assert job["state"] == "done"
  assert job["error"] is None
  assert "output" not in job
  assert f"Stopped {APP}" in read_log(job)
  assert job["started_at"] and job["finished_at"]

  assert client.get("/apps").json()["apps"][0]["status"] == "stopped"
  assert client.get(f"/jobs/{job['id']}").json() == job


def _compose_calls(kelso_env) -> list[list[str]]:
  return [
    json.loads(line)["args"]
    for line in kelso_env.docker_log.read_text().splitlines()
    if json.loads(line)["args"][:1] == ["compose"]
  ]


def test_restart_runs_as_a_job(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=root")
  kelso_env.run("config", APP, "admin_user=alice")
  assert client.get(f"/apps/{APP}").json()["changes_pending"] is True

  job = submit(client, jobs, "restart", {"app": APP})
  assert job["state"] == "done", job["error"]
  assert f"Restarted {APP}" in read_log(job)
  view = client.get(f"/apps/{APP}").json()
  assert view["status"] == "ok"
  assert view["changes_pending"] is False


def test_load_stops_reloads_and_starts_a_running_app(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=root")
  manifest = kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"
  manifest.write_text(manifest.read_text().replace("Basic Features", "Renamed"))

  job = submit(client, jobs, "load", {"app": APP})
  assert job["state"] == "done", job["error"]
  assert f"Restarted {APP}" in read_log(job)
  assert client.get(f"/apps/{APP}").json()["status"] == "ok"
  loaded = (kelso_env.run_root / APP / "app_bundle" / "manifest.toml").read_text()
  assert 'display_name = "Renamed"' in loaded
  assert _compose_calls(kelso_env) == [
    ["compose", "up", "-d"],
    ["compose", "down"],
    ["compose", "up", "-d"],
  ]


def test_load_reloads_a_stopped_app_without_starting(kelso_env, client, jobs):
  kelso_env.run("load", APP)
  manifest = kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"
  manifest.write_text(manifest.read_text().replace("Basic Features", "Renamed"))

  job = submit(client, jobs, "load", {"app": APP})
  assert job["state"] == "done", job["error"]
  assert "Restarted" not in read_log(job)
  assert client.get("/apps").json()["apps"][0]["status"] == "stopped"
  loaded = (kelso_env.run_root / APP / "app_bundle" / "manifest.toml").read_text()
  assert 'display_name = "Renamed"' in loaded
  assert _compose_calls(kelso_env) == []


def test_load_unknown_app_is_refused(kelso_env, client):
  response = client.post(
    "/jobs", json={"verb": "load", "args": {"app": "nope"}, "started_by": BY}
  )
  assert response.status_code == 400
  assert "No app matching" in response.json()["error"]


def test_failed_job_carries_the_error(kelso_env, client, jobs):
  kelso_env.run("load", "basic-features")

  job = submit(client, jobs, "start", {"app": "basic-features"})
  assert job["state"] == "failed"
  assert "admin_user is unset" in job["error"]
  assert "admin_user is unset" in read_log(job)


def test_jobs_are_listed_newest_first(kelso_env, client, jobs):
  kelso_env.run("load", "basic-features")
  submit(client, jobs, "load", {"app": "basic-features"})
  submit(client, jobs, "stop", {"app": "basic-features"})

  listed = client.get("/jobs").json()["jobs"]
  assert [job["verb"] for job in listed] == ["stop", "load"]


def test_unknown_job_is_404(kelso_env, client):
  assert client.get("/jobs/deadbeef").status_code == 404


def test_a_job_files_activity_that_the_api_serves(kelso_env, client, jobs):
  job = submit(client, jobs, "load", {"app": "basic-features"})
  assert job["state"] == "done"
  # The finished job points at its own output file...
  assert job["log"] and job["log"].endswith(f".{APP}.load.log")

  runs = client.get("/activity").json()["activity"]
  assert runs[0]["verb"] == "load"
  assert runs[0]["app_id"] == APP
  assert runs[0]["status"] == "ok"
  assert runs[0]["log"] == job["log"]

  body = client.get(f"/activity/{job['log']}").json()
  assert body["app_id"] == APP
  assert body["state"] == "ok"
  assert f"Loaded {APP}" in body["text"]


def test_a_failed_job_still_files_activity_with_its_error(kelso_env, client, jobs):
  kelso_env.run("load", "basic-features")
  job = submit(client, jobs, "start", {"app": "basic-features"})
  assert job["state"] == "failed"

  runs = client.get("/activity").json()["activity"]
  assert runs[0]["status"] == "error"
  body = client.get(f"/activity/{job['log']}").json()
  assert body["state"] == "error"
  assert "admin_user is unset" in body["text"]


def test_a_running_job_tees_output_to_its_log(kelso_env, jobs, monkeypatch):
  import logging

  from kelso.jobs import JOBS, Job
  from kelso.lib.activity import run_state

  class LiveJob(Job):
    name = "load"
    required_args = ("app",)

    def init(self, ctx, kwargs):
      self.app = str(ctx.resolve_app_id(kwargs["app"]))

    def run(self, ctx) -> None:
      logging.getLogger("kelso").info("live line")
      running = [job for job in jobs.list() if job["state"] == "running"]
      assert len(running) == 1
      assert running[0]["log"]
      text = (ctx.config.activity_root / running[0]["log"]).read_text()
      assert "# kelso load" in text
      assert "live line" in text
      assert run_state(text) == "running"
      logging.getLogger("kelso").info("done")

  monkeypatch.setitem(JOBS, "load", LiveJob)
  job = jobs.submit("load", {"app": "basic-features"}, ctx(), started_by="api")
  jobs.run_pending()
  finished = jobs.get(job["id"])
  assert finished is not None
  assert finished["state"] == "done"
  body = (kelso_env.root / "var" / "logs" / finished["log"]).read_text()
  assert "— ok" in body
  assert "live line" in body
  assert "done" in body


def test_activity_log_rejects_a_bad_name(kelso_env, client):
  assert client.get("/activity/nope.log").status_code == 404
  assert client.get("/activity/..%2F..%2Fetc%2Fpasswd").status_code == 404


def _load_cmd_demo(kelso_env):
  app_dir = kelso_env.local_repo / "cmd-demo.klso"
  app_dir.mkdir()
  (app_dir / "manifest.toml").write_text(
    '[app]\nversion = "1"\nnetwork_mode = "open"\n\n'
    '[run.main]\nimage = "alpine:latest"\n'
    'cmd = ["/bin/sh", "-c", "sleep infinity"]\n\n'
    '[commands.ping]\ncmd = "echo pong"\ndesc = "Print pong"\n'
  )


def test_cmd_verb_runs_a_manifest_command_as_a_job(kelso_env, client, jobs):
  _load_cmd_demo(kelso_env)
  kelso_env.run("start", "cmd-demo")

  job = submit(client, jobs, "cmd", {"app": "cmd-demo", "command": "ping"})
  assert job["state"] == "done", job["error"]
  assert "ping" in read_log(job)

  # It reached docker as an exec of the declared argv, not something the caller
  # supplied.
  calls = [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]
  assert any(call[:3] == ["compose", "exec", "main"] for call in calls)

  # And it filed activity like every other job.
  runs = client.get("/activity?app=cmd-demo").json()["activity"]
  assert runs[0]["verb"] == "cmd"
  assert runs[0]["status"] == "ok"


def test_cmd_verb_forwards_extra_arguments(kelso_env, client, jobs):
  _load_cmd_demo(kelso_env)
  kelso_env.run("start", "cmd-demo")

  job = submit(
    client,
    jobs,
    "cmd",
    {"app": "cmd-demo", "command": "ping", "args": 'extra "two words"'},
  )
  assert job["state"] == "done", job["error"]
  calls = [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]
  execs = [call for call in calls if call[:3] == ["compose", "exec", "main"]]
  assert execs
  # The box is split the way a shell would; the words reach `kelso` as typed.
  assert execs[-1][-3:] == ["ping", "extra", "two words"]


def test_cmd_verb_requires_a_command_argument(kelso_env, client):
  response = client.post(
    "/jobs", json={"verb": "cmd", "args": {"app": APP}, "started_by": BY}
  )
  assert response.status_code == 400
  assert "command" in response.json()["error"]


def test_cmd_verb_reports_an_unknown_command(kelso_env, client):
  kelso_env.start("basic-features", "admin_user=root")
  response = client.post(
    "/jobs",
    json={
      "verb": "cmd",
      "args": {"app": "basic-features", "command": "nope"},
      "started_by": BY,
    },
  )
  assert response.status_code == 400
  assert "nope" in response.json()["error"]


def test_backups_before_any_are_taken(kelso_env, client):
  body = client.get("/backups").json()
  assert body["backups"] == []
  assert body["last_run"] is None
  assert body["schedule"] is None
  assert body["keep"] == {"daily": 3, "weekly": 2, "monthly": 1, "manual": 5}
  assert len(body["kelso_id"]) == 16


def test_backups_lists_each_app_backup_newest_first(kelso_env, client, jobs):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  job = submit(client, jobs, "backup", {"app": "ports-demo"})
  assert job["state"] == "done", job["error"]
  body = client.get("/backups").json()
  [row] = body["backups"]
  assert row["app_id"] == "ports-demo"
  assert row["reason"] == "manual"
  assert row["size"] > 0
  assert body["last_run"]["backed_up"] == ["ports-demo"]

  job = submit(
    client, jobs, "delete-backup", {"app": "ports-demo", "backup": row["id"]}
  )
  assert job["state"] == "done", job["error"]
  assert client.get("/backups").json()["backups"] == []


def test_a_destination_that_is_not_there_is_reported(kelso_env, client, tmp_path):
  backups = kelso_env.root / "backups"
  if backups.exists():
    backups.rmdir()
  backups.symlink_to(tmp_path / "gone")
  body = client.get("/backups").json()
  assert "not there" in body["problem"]


def test_restore_verb(kelso_env, client, jobs):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  taken = kelso_env.run("backup", "run", "ports-demo")
  assert taken.returncode == 0, taken.stderr
  backup_id = taken.stdout.split("Backup ")[1].split()[0]
  job = submit(client, jobs, "restore", {"app": "ports-demo", "backup": backup_id})
  assert job["state"] == "done", job["error"]
  assert "Restored" in read_log(job)


def test_restore_unknown_backup_is_refused(kelso_env, client):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  assert kelso_env.run("backup", "run", "ports-demo").returncode == 0
  response = client.post(
    "/jobs",
    json={
      "verb": "restore",
      "args": {"app": "ports-demo", "backup": "nope"},
      "started_by": BY,
    },
  )
  assert response.status_code == 400
  assert "No backup nope" in response.json()["error"]


@pytest.mark.parametrize(
  ("body", "expected"),
  [
    # Shape, rejected by the JobSubmission model...
    ([1, 2], "valid dictionary"),
    ({"args": {"app": "basic-features"}}, "verb: Field required"),
    ({"verb": "stop", "args": {"app": 3}}, "args.app: Input should be a valid str"),
    ({"verb": "stop", "app": "basic-features"}, "app: Extra inputs"),
    ({"verb": "stop", "args": {"app": "x"}}, "started_by: Field required"),
    (
      {"verb": "stop", "args": {"app": "x"}, "started_by": "a b"},
      "Invalid identifier",
    ),
    # ...and meaning, which only a live context can judge.
    (
      {"verb": "explode", "args": {"app": "basic-features"}, "started_by": BY},
      "Unknown verb",
    ),
    ({"verb": "stop", "args": {}, "started_by": BY}, "requires argument"),
  ],
)
def test_submission_is_refused_with_a_reason(kelso_env, client, body, expected):
  response = client.post("/jobs", json=body)
  assert response.status_code == 400, response.text
  assert expected in response.json()["error"]


def test_empty_body_is_refused(kelso_env, client):
  response = client.post("/jobs")
  assert response.status_code == 400
  assert "error" in response.json()


def test_every_error_has_the_same_shape(kelso_env, client):
  for response in (
    client.get("/apps/nope"),
    client.get("/nowhere"),
    client.delete("/apps"),
    client.post("/jobs", json={"nonsense": True}),
  ):
    assert response.status_code >= 400
    assert set(response.json()) == {"error"}, response.text


def test_openapi_documents_the_surface(kelso_env, client):
  spec = client.get("/openapi.json")
  assert spec.status_code == 200
  paths = spec.json()["paths"]
  assert {
    "/apps",
    "/apps/{app_id}",
    "/catalog",
    "/jobs",
    "/jobs/{job_id}",
    "/backups",
  } <= set(paths)
  assert "post" in paths["/jobs"]


@pytest.mark.parametrize(
  "app",
  ["nope", "/etc/passwd", "../../etc", "tests/fixtures/apps/ports-demo.klso"],
)
def test_verbs_take_ids_of_loaded_apps_and_nothing_else(kelso_env, client, app):
  response = client.post(
    "/jobs", json={"verb": "load", "args": {"app": app}, "started_by": BY}
  )
  assert response.status_code == 400
  assert "No app matching" in response.json()["error"]


def test_verbs_reject_arguments_they_do_not_declare(kelso_env, client):
  response = client.post(
    "/jobs",
    json={
      "verb": "stop",
      "args": {"app": "basic-features", "bundle": "/tmp/evil.klso"},
      "started_by": BY,
    },
  )
  assert response.status_code == 400
  assert "no argument 'bundle'" in response.json()["error"]


# --- host volumes ----------------------------------------------------------


def test_host_volumes_round_trip_over_the_api(kelso_env, client):
  fresh = kelso_env.root / "extra-data"
  fresh.mkdir()

  listed = client.get("/host-volumes").json()["host_volumes"]
  assert [v["tag"] for v in listed] == ["media", "other"]

  created = client.post(
    "/host-volumes", json={"tag": "extra", "path": str(fresh), "readonly": True}
  )
  assert created.status_code == 201, created.text
  entry = {v["tag"]: v for v in created.json()["host_volumes"]}["extra"]
  assert entry["path"] == str(fresh)
  assert entry["readonly"] is True
  assert entry["exists"] is True

  # The response reflects config.toml after the write, not the request's own
  # stale read of it.
  assert "extra" in kelso_env.config.read_text()

  replaced = client.put("/host-volumes/extra", json={"path": str(fresh)})
  assert replaced.status_code == 200
  assert {v["tag"]: v for v in replaced.json()["host_volumes"]}["extra"][
    "readonly"
  ] is False

  removed = client.delete("/host-volumes/extra")
  assert removed.status_code == 200
  assert "extra" not in [v["tag"] for v in removed.json()["host_volumes"]]
  assert "[host_volume.extra]" not in kelso_env.config.read_text()


def test_host_volume_refusals_keep_config_intact(kelso_env, client):
  before = kelso_env.config.read_text()

  missing = client.post("/host-volumes", json={"tag": "x", "path": "/no/such/dir"})
  assert missing.status_code == 400
  assert "No such directory" in missing.json()["error"]

  duplicate = client.post(
    "/host-volumes", json={"tag": "media", "path": str(kelso_env.root)}
  )
  assert duplicate.status_code == 400
  assert "already exists" in duplicate.json()["error"]

  assert client.put("/host-volumes/nope", json={"path": "/tmp"}).status_code == 404
  assert client.delete("/host-volumes/nope").status_code == 404

  assert kelso_env.config.read_text() == before


def test_volumes_view_reports_ownership_and_use(kelso_env, client):
  assert kelso_env.start(APP, "admin_user=root").returncode == 0
  (kelso_env.volumes_root / "data" / APP / "config" / "db.txt").write_text("xy")

  body = client.get("/volumes").json()
  volumes = {v["name"]: v for v in body["volumes"]}
  assert volumes["config"]["app_id"] == APP
  assert volumes["config"]["kind"] == "data"
  assert volumes["config"]["use"] == "in use"
  assert volumes["config"]["bytes"] is None
  # The set of directories is kelsod's to name; the UI renders what it sends.
  dirs = {d["name"]: d for d in body["kelso_dirs"]}
  assert set(dirs) == {"repos", "backups", "var"}
  assert all(d["description"] for d in dirs.values())
  assert all(d["bytes"] is None for d in dirs.values())

  media_dir = kelso_env.root / "external-data"
  media_dir.mkdir(exist_ok=True)
  (media_dir / "clip").write_bytes(b"abcd")
  record_volume_sizes(ctx())
  body = client.get("/volumes").json()
  volumes = {v["name"]: v for v in body["volumes"]}
  assert volumes["config"]["bytes"] == 2
  dirs = {d["name"]: d for d in body["kelso_dirs"]}
  assert dirs["var"]["bytes"] > 0
  # repos/local holds the fixture bundles, so it is gauged and non-empty.
  assert dirs["repos"]["bytes"] > 0
  media = {v["tag"]: v for v in client.get("/host-volumes").json()["host_volumes"]}
  assert media["media"]["bytes"] == 4
  roots = {r["kind"]: r for r in body["volume_roots"]}
  assert set(roots) == {"bulk", "data", "logs", "temp"}
  assert roots["data"]["bytes"] == 2
  assert roots["data"]["device"]
  assert roots["data"]["used"] > 0
  assert roots["data"]["available"] > 0


def test_app_detail_volume_sizes_come_from_gauges(kelso_env, client):
  assert kelso_env.start(APP, "admin_user=root").returncode == 0
  (kelso_env.volumes_root / "data" / APP / "config" / "db.txt").write_text("xyz")

  # Before volume-metrics has run there is no gauge, and no size is invented.
  before = {v["name"]: v for v in client.get(f"/apps/{APP}").json()["volumes"]}
  assert before["config"]["bytes"] is None

  record_volume_sizes(ctx())

  after = {v["name"]: v for v in client.get(f"/apps/{APP}").json()["volumes"]}
  assert after["config"]["bytes"] == 3
  # `bin` is an app volume: shipped with the bundle, under the run dir rather
  # than a volume root, and gauged there so it is not the one hole left.
  assert after["bin"]["kind"] == "app"
  assert after["bin"]["bytes"] is not None


def test_volume_data_outliving_its_manifest_still_shows_up(kelso_env, client):
  assert kelso_env.start(APP, "admin_user=root").returncode == 0
  assert kelso_env.run("stop", APP).returncode == 0
  assert {v["name"] for v in client.get("/volumes").json()["volumes"]} == {
    "config",
    "cache",
  }

  manifest = kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"
  # Dropped from [volumes] *and* from the unit that mounted it -- a manifest
  # that declares neither is what re-loading leaves data behind for.
  text = manifest.read_text().replace(
    'config = { kind = "data", desc = "persistent app data" }', ""
  )
  manifest.write_text(text.replace('config = "/myapp/config", ', ""))
  assert kelso_env.run("load", APP).returncode == 0

  volumes = {v["name"]: v for v in client.get("/volumes").json()["volumes"]}
  assert volumes["config"]["use"] == "orphaned", "data left behind, flagged"
  assert volumes["cache"]["use"] == "idle"

  refused = client.delete(f"/volumes/{APP}/cache")
  assert refused.status_code == 400
  assert "no orphaned volume 'cache'" in refused.json()["error"]
  assert (kelso_env.volumes_root / "temp" / APP / "cache").is_dir()

  deleted = client.delete(f"/volumes/{APP}/config")
  assert deleted.status_code == 200, deleted.text
  assert not (kelso_env.volumes_root / "data" / APP / "config").exists()
  assert {v["name"] for v in deleted.json()["volumes"]} == {"cache"}


def test_an_unloaded_apps_volumes_are_kept_not_orphaned(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("unload", APP, "--yes").returncode == 0

  uses = {v["use"] for v in client.get("/volumes").json()["volumes"]}
  assert uses == {"unloaded"}
  assert client.delete(f"/volumes/{APP}/config").status_code == 400
  assert (kelso_env.volumes_root / "data" / APP / "config").is_dir()


# --- the single app view ---------------------------------------------------


def test_app_view_carries_what_a_detail_page_needs(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  body = client.get(f"/apps/{APP}").json()

  unit = body["units"][0]
  assert unit["command"]
  # Placeholders, as the manifest wrote them. The *resolved* environment is
  # AppRunData.config_env and carries secret values; it must never appear.
  assert unit["environment"]["ADMIN_PASS"] == "${admin_pass}"

  assert "security" not in body
  access = {p["category"]: p for p in body["access"]}
  assert access["Outbound"] == {
    "category": "Outbound",
    "level": "caution",
    "summary": "open — reaches any internet or LAN host, unlogged",
    "details": [],
    "source": ["app", "network_mode"],
  }
  assert access["Host access"] == {
    "category": "Host access",
    "level": "info",
    "summary": "none",
    "details": [],
    "source": [],
  }


def test_app_view_never_leaks_a_secret_through_the_environment(kelso_env, client):
  assert kelso_env.start(APP, "admin_user=root").returncode == 0
  _, secret = ctx().app_store(APP).get_config("admin_pass")
  assert secret
  assert secret not in json.dumps(client.get(f"/apps/{APP}/config-request").json())


def test_setting_config_through_the_api(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0

  updated = client.post(
    f"/apps/{APP}/config-response", json={"values": {"admin_user": "alice"}}
  )
  assert updated.status_code == 200, updated.text
  fields = {f["name"]: f for f in updated.json()["fields"]}
  # The response is read back after the write, not from the request's context.
  assert fields["admin_user"]["value"] == "alice"
  assert updated.json()["missing"] == []


def test_resubmitting_unchanged_values_writes_nothing(kelso_env, client):
  kelso_env.start(APP, "admin_user=root")
  before = client.get(f"/apps/{APP}/config-request").json()["fields"]

  again = client.post(
    f"/apps/{APP}/config-response",
    json={"values": {f["name"]: f["value"] for f in before if f["value"]}},
  )

  assert again.status_code == 200, again.text
  assert again.json()["fields"] == before


def test_configuring_a_gateway_provider_through_the_api(kelso_env, client):
  refused = client.get("/gateway-providers/cf/config-request")
  assert refused.status_code == 400
  assert "needs a kind" in refused.json()["error"]

  request = client.get("/gateway-providers/cf/config-request?kind=cloudflare_tunnel")
  assert request.status_code == 200, request.text
  assert "api_token" in {f["name"] for f in request.json()["fields"]}

  written = client.post(
    "/gateway-providers/cf/config-response?kind=cloudflare_tunnel",
    json={
      "values": {
        "domain": "example.com",
        "route_address": "10.0.0.5",
        "account_id": "acct-1",
        "tunnel_id": "tun-1",
        "api_token": "cf-token",
      }
    },
  )
  assert written.status_code == 200, written.text
  assert {"tag": "cf", "kind": "cloudflare_tunnel", "domain": "example.com"} in (
    written.json()["gateway_providers"]
  )
  assert "cf-token" not in json.dumps(
    client.get("/gateway-providers/cf/config-request").json()
  )


def test_gateway_providers_lists_what_can_be_added_but_not_noop(kelso_env, client):
  body = client.get("/gateway-providers").json()
  assert "cloudflare_tunnel" in body["kinds"]
  assert "noop" not in body["kinds"]
  assert all(p["tag"] != "none" for p in body["gateway_providers"])


@pytest.fixture
def noop_routes(monkeypatch) -> NoopGatewayProvider:
  provider = NoopGatewayProvider(domain="kelso.localhost")
  monkeypatch.setattr(NoopGatewayProvider, "from_config", lambda *a: provider)
  return provider


def test_published_routes_name_their_app(kelso_env, client, noop_routes):
  noop_routes.register_route(RouteSpec(AppID("demo"), 41001, "demo", "kelso.localhost"))
  noop_routes.routes["stray"] = ":80"

  body = client.get("/gateway-providers/web/routes").json()

  assert body["routes"] == [
    {
      "subdomain": "demo",
      "url": "https://demo.kelso.localhost",
      "destination": ":41001",
      "app": "demo",
    },
    {
      "subdomain": "stray",
      "url": "https://stray.kelso.localhost",
      "destination": ":80",
      "app": None,
    },
  ]
  assert client.get("/gateway-providers/nope/routes").status_code == 404


def test_removing_a_published_route(kelso_env, client, noop_routes):
  noop_routes.register_route(RouteSpec(AppID("demo"), 41001, "demo", "kelso.localhost"))
  noop_routes.routes["stray"] = ":80"

  assert client.delete("/gateway-providers/web/routes/demo").status_code == 200
  assert "demo" not in noop_routes.routes

  missing = client.delete("/gateway-providers/web/routes/demo")
  assert missing.status_code == 400
  assert "No route demo.kelso.localhost" in missing.json()["error"]
  foreign = client.delete("/gateway-providers/web/routes/stray")
  assert foreign.status_code == 400
  assert "not published by kelso" in foreign.json()["error"]
  assert "stray" in noop_routes.routes


def test_binding_a_host_volume_through_the_api(kelso_env, client):
  (kelso_env.root / "external-data").mkdir()
  assert kelso_env.run("load", "host-volumes").returncode == 0

  bound = client.post(
    "/apps/host-volumes/config-response",
    json={"values": {"volume.hostvol1": "media"}},
  )
  assert bound.status_code == 200, bound.text
  volumes = {v["name"]: v for v in client.get("/apps/host-volumes").json()["volumes"]}
  assert volumes["hostvol1"]["bind"] == "media"


def test_config_changes_are_refused_with_a_reason(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0

  for values, expected in (
    ({"nope": "x"}, "no config named 'nope'"),
    # `config` is a data volume, so it is not offered as a bind at all.
    ({"volume.config": "media"}, "no config named 'volume.config'"),
    ({"route.main": "web"}, "no config named 'route.main'"),
  ):
    refused = client.post(f"/apps/{APP}/config-response", json={"values": values})
    assert refused.status_code == 400, refused.text
    assert expected in refused.json()["error"]


def test_apps_and_catalog_agree_on_state(kelso_env, client, jobs):
  def catalog_entry():
    catalogs = client.get("/catalog").json()["catalogs"]
    return {app["app_id"]: app for app in catalogs[0]["apps"]}[APP]

  assert catalog_entry()["state"] == "available"
  assert client.get("/apps").json()["apps"] == []

  assert submit(client, jobs, "load", {"app": APP})["state"] == "done"
  app = client.get("/apps").json()["apps"][0]
  assert app["state"] == "loaded"
  assert "app_bundle" not in app
  assert catalog_entry()["state"] == "loaded"
  # `status` is about containers and stays its own axis.
  assert app["status"] == "stopped"

  # /apps is the loaded list; an unloaded app is the catalog's to report.
  kelso_env.run("unload", APP, "-y")
  assert client.get("/apps").json()["apps"] == []
  assert catalog_entry()["state"] == "unloaded"

  kelso_env.run("stop", APP)
  kelso_env.run("rm", "--purge", APP, "-y")
  assert client.get("/apps").json()["apps"] == []
  assert catalog_entry()["state"] == "available"


def test_unload_verb_keeps_data_and_config(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=alice")
  data = kelso_env.volumes_root / "data" / APP / "config"
  (data / "app.db").write_text("rows")

  job = submit(client, jobs, "unload", {"app": APP})
  assert job["state"] == "done", job["error"]
  assert (data / "app.db").read_text() == "rows"
  assert kelso_env.app_logtab(APP).exists()
  assert client.get("/apps").json()["apps"] == []


def test_rm_purge_takes_everything(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=alice")
  kelso_env.run("stop", APP)
  job = submit(client, jobs, "rm", {"app": APP, "tier": "purge"})
  assert job["state"] == "done", job["error"]
  assert not (kelso_env.volumes_root / "data" / APP).exists()
  assert not kelso_env.app_logtab(APP).exists()


def test_rm_verb_takes_a_tier(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=alice")
  kelso_env.run("stop", APP)
  data = kelso_env.volumes_root / "data" / APP / "config"
  (data / "app.db").write_text("rows")

  job = submit(client, jobs, "rm", {"app": APP, "tier": "reset"})
  assert job["state"] == "done", job["error"]
  assert not data.exists()
  assert not (kelso_env.run_root / APP).exists()
  assert "config/admin_user" in kelso_env.app_logtab(APP).read_text()

  refused = client.post(
    "/jobs",
    json={"verb": "rm", "args": {"app": APP, "tier": "x"}, "started_by": BY},
  )
  assert refused.status_code == 400


def test_removal_verbs_refuse_an_unknown_app(kelso_env, client):
  for verb in ("unload", "rm"):
    response = client.post(
      "/jobs", json={"verb": verb, "args": {"app": "nope"}, "started_by": BY}
    )
    assert response.status_code == 400, verb


def test_a_freshly_started_app_has_nothing_pending(kelso_env, client):
  kelso_env.start(APP, "admin_user=alice")
  assert client.get(f"/apps/{APP}").json()["changes_pending"] is False


def test_config_set_after_a_start_is_pending_until_the_next_one(kelso_env, client):
  kelso_env.start(APP, "admin_user=alice")
  kelso_env.run("config", APP, "admin_user=bob")
  assert client.get(f"/apps/{APP}").json()["changes_pending"] is True
  kelso_env.run("restart", APP)
  assert client.get(f"/apps/{APP}").json()["changes_pending"] is False


def test_a_subdomain_change_is_pending_until_a_start_rederives_routes(
  kelso_env, client
):
  kelso_env.run("load", "routes-demo")
  kelso_env.run("config", "routes-demo", "subdomain=pics")
  assert client.get("/apps/routes-demo").json()["changes_pending"] is True
  kelso_env.run("start", "routes-demo")
  assert client.get("/apps/routes-demo").json()["changes_pending"] is False


def test_route_assignment_is_recorded_without_calling_the_provider(
  kelso_env, client, jobs
):
  submit(client, jobs, "load", {"app": "routes-demo"})
  response = client.post(
    "/apps/routes-demo/config-response", json={"values": {"route.main": "web"}}
  )
  assert response.status_code == 200, response.text
  # The default provider again, so nothing changed and nothing is pending.
  assert client.get("/apps/routes-demo").json()["changes_pending"] is False


# --- metrics ---------------------------------------------------------------


def _gauge_line(ago_s: int, name: str, value: str) -> str:
  ts = (
    (datetime.now(UTC) - timedelta(seconds=ago_s))
    .isoformat(timespec="seconds")
    .replace("+00:00", "Z")
  )
  return f"{ts}\tset\tgauge/{name}\t{value}\n"


def test_metrics_empty_when_nothing_recorded(kelso_env, client):
  body = client.get("/metrics").json()
  assert body["metrics"] == {}
  assert body["until"] - body["since"] == 3600


def test_metrics_returns_recent_gauge_history(kelso_env, client):
  c = ctx()
  c.record_gauge("host_cpu_used_ratio", 0.4)
  c.record_gauge("host_mem_used_ratio", 0.5)
  c.record_gauge("cpu_used_ratio/demo.app", 0.1)

  body = client.get("/metrics?prefix=host_cpu_used_ratio&hours=1").json()
  series = body["metrics"]["host_cpu_used_ratio"]
  assert len(series) == 1
  assert series[0]["v"] == 0.4
  assert "t" in series[0]
  assert "host_mem_used_ratio" not in body["metrics"]
  assert "cpu_used_ratio/demo.app" not in body["metrics"]
  assert body["step"] == 300
  assert body["latest"]["host_cpu_used_ratio"]["v"] == 0.4


def test_metrics_drops_points_older_than_hours(kelso_env, client):
  c = ctx()
  with c.config.metrics_log.open("a") as f:
    f.write(_gauge_line(7200, "host_cpu_used_ratio", "0.9"))
  c.record_gauge("host_cpu_used_ratio", 0.2)

  body = client.get("/metrics?prefix=host_cpu_used_ratio&hours=1").json()
  assert [p["v"] for p in body["metrics"]["host_cpu_used_ratio"]] == [0.2]


def test_metrics_refuses_hours_below_one(kelso_env, client):
  response = client.get("/metrics?hours=0")
  assert response.status_code == 400
  assert "hours must be >= 1" in response.json()["error"]


def test_a_loaded_app_whose_manifest_no_longer_parses_has_no_orphans(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  manifest = kelso_env.run_root / APP / "app_bundle" / "manifest.toml"
  manifest.write_text(manifest.read_text() + "\n[nonsense]\n")

  uses = {v["use"] for v in client.get("/volumes").json()["volumes"]}
  assert uses == {"unknown"}
  assert client.delete(f"/volumes/{APP}/config").status_code == 400


def test_app_routes_say_where_they_answer_on_the_host(kelso_env, client):
  assert kelso_env.run("load", "routes-demo").returncode == 0
  routes = client.get("/apps/routes-demo").json()["routes"]
  assert routes
  for route in routes:
    assert route["host_url"] == f"{route['scheme']}://127.0.0.1:{route['host_port']}"


def test_app_view_resolves_the_environment_but_never_a_secret(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("config", APP, "admin_user=alice").returncode == 0
  _, secret = ctx().app_store(APP).get_config("admin_pass")
  body = client.get(f"/apps/{APP}").json()

  [unit] = body["units"]
  assert unit["environment"]["ADMIN_USER"] == "${admin_user}"
  assert unit["resolved_environment"]["ADMIN_USER"] == "alice"
  assert unit["resolved_environment"]["ADMIN_PASS"] == "<secret>"
  assert secret not in json.dumps(body)


def test_app_volumes_show_as_their_place_in_the_bundle(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  volumes = {v["name"]: v for v in client.get(f"/apps/{APP}").json()["volumes"]}
  assert volumes["bin"]["path"] == "$app/bin"


def test_host_reports_its_size_and_the_disks_kelso_uses(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  body = client.get("/host").json()
  assert body["cpus"] > 0
  assert 0 < body["memory_used_bytes"] <= body["memory_bytes"]
  assert body["uptime_seconds"] > 0
  assert body["processes"] > 0
  assert len(body["load"]) == 3
  [disk] = body["disks"]
  assert 0 < disk["used_bytes"] <= disk["total_bytes"]
  assert "data" in disk["holds"]
  assert disk["gauge"].startswith("host_drive_used_ratio/")


def test_kelso_ui_expects_the_api_version_kelsod_speaks():
  web = (
    Path(__file__).parent.parent / "apps" / "net.klso.kelso-ui.klso" / "ui" / "web.py"
  )
  needs = re.search(r"^NEEDS_API = (\d+)$", web.read_text(), re.M)
  assert needs and int(needs[1]) == API_VERSION


def test_the_scheduled_backup_backs_up_everything(kelso_env, client, jobs):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  job = submit(client, jobs, "scheduled-backup", {})
  assert job["state"] == "done", job["error"]
  last = client.get("/backups").json()["last_run"]
  assert last["reason"] == "scheduled"
  assert last["everything"] is True
  assert last["backed_up"] == ["ports-demo"]


def test_cleanup_shows_its_plan_and_runs_as_a_job(kelso_env, client, jobs):
  kelso_env.seed_db(
    {
      "routes/io.example.abandoned/web": {
        "name": "web",
        "subdomain": "",
        "run_unit_name": "main",
        "host_port": 41000,
        "container_port": 8080,
        "proto": "tcp",
        "scheme": "http",
      }
    }
  )
  plan = client.get("/cleanup").json()["unused"]
  assert [(i["kind"], i["app"]) for i in plan["items"]] == [
    ("routes", "io.example.abandoned")
  ]

  job = submit(client, jobs, "cleanup", {})
  assert job["state"] == "done", job
  assert client.get("/cleanup").json()["unused"]["items"] == []


def test_cleanup_temp_lists_each_apps_temp_and_whether_it_runs(kelso_env, client, jobs):
  assert submit(client, jobs, "load", {"app": APP})["state"] == "done"
  cache = kelso_env.volumes_root / "temp" / APP / "cache"
  (cache / "junk").write_text("x")
  view = client.get("/cleanup").json()
  assert view["temp"]["apps"] == [{"app": APP, "size": None, "running": False}]
  assert view["unused"]["items"] == []

  assert submit(client, jobs, "cleanup", {"temp": "yes"})["state"] == "done"
  assert not (cache / "junk").exists()
  assert client.get("/cleanup").json()["temp"]["apps"] == []


def test_builtins_list_kelsos_own_schedule(kelso_env, client, jobs):
  builtins = {b["verb"]: b for b in client.get("/builtins").json()["builtins"]}
  assert set(builtins) == {
    "host-metrics",
    "cron-tick",
    "volume-metrics",
    "metrics-rollup",
    "image-check",
    "scheduled-backup",
  }
  assert builtins["host-metrics"]["every"] == "every 5 min"
  assert builtins["host-metrics"]["next_at"]
  assert builtins["host-metrics"]["last"] is None

  job = submit(client, jobs, "host-metrics", {})
  assert job["log"], "a run started by hand is recorded"
  builtins = {b["verb"]: b for b in client.get("/builtins").json()["builtins"]}
  assert builtins["host-metrics"]["last"]["id"] == job["id"]


def test_log_lines_from_every_unit_come_out_in_time_order():
  from kelso.lib.lifecycle.run import in_time_order

  text = (
    "main-1   | 2026-12-09T23:18:23.212391525Z Audited 29 packages\n"
    "main-1   | 2026-12-09T23:18:34.750087580Z signed in | ok\n"
    "proxy-1  | 2026-12-09T23:18:22.914706615Z Starting provider\n"
    "proxy-1  | 2026-12-09T23:18:22.914758355Z \n"
  )

  assert in_time_order(text) == (
    "proxy-1  | Starting provider\n"
    "proxy-1  | \n"
    "main-1   | Audited 29 packages\n"
    "main-1   | signed in | ok\n"
  )
