import json
import re
import shutil
import socket
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kelso.daemon.api import API_VERSION, create_app
from kelso.daemon.jobs import JobRunner
from kelso.lib.apps import AppID
from kelso.lib.config import load_config
from kelso.lib.gateways import NoopGatewayProvider, RouteSpec
from kelso.lib.kelso import KelsoCtx
from kelso.lib.metric import record_volume_sizes
from tests.jobs import run_pending

APP = "net.klso.basic-features"
# Who these tests' jobs say started them; POST /jobs requires one.
BY = "test"


def ctx() -> KelsoCtx:
  config = load_config()
  assert config is not None
  return KelsoCtx(config)


@pytest.fixture
def jobs() -> JobRunner:
  return JobRunner()


@pytest.fixture
def client(jobs: JobRunner):
  with TestClient(create_app(jobs)) as c:
    yield c


def read_log(job) -> str:
  assert job["log"]
  config = load_config()
  assert config is not None
  return (config.activity_root / job["log"]).read_text()


def submit(client: TestClient, jobs: JobRunner, verb: str, args: dict[str, str]):
  response = client.post("/jobs", json={"verb": verb, "args": args, "started_by": BY})
  assert response.status_code == 202, response.text
  run_pending(jobs)
  return jobs.get(response.json()["id"])


def finish(client: TestClient, jobs: JobRunner, verb: str, args: dict[str, str]):
  job = submit(client, jobs, verb, args)
  assert job["state"] == "done", job["error"]
  return job


def refusal(client: TestClient, verb: str, args: dict[str, str]) -> str:
  response = client.post("/jobs", json={"verb": verb, "args": args, "started_by": BY})
  assert response.status_code == 400, response.text
  return response.json()["error"]


def by_name(rows, key: str = "name") -> dict:
  return {row[key]: row for row in rows}


def catalog_apps(client: TestClient) -> dict:
  catalogs = client.get("/catalog").json()["catalogs"]
  return by_name([app for catalog in catalogs for app in catalog["apps"]], "app_id")


def bundle_manifest(kelso_env) -> Path:
  return kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"


def _compose_calls(kelso_env) -> list[list[str]]:
  return [args for args in kelso_env.docker_calls() if args[:1] == ["compose"]]


def test_a_job_records_who_started_it(kelso_env, client, jobs):
  for started_by in ("a-script", "kelso_ui"):
    response = client.post(
      "/jobs",
      json={"verb": "load", "args": {"app": APP}, "started_by": started_by},
    )
    assert response.json()["started_by"] == started_by
  run_pending(jobs)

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
  assert client.get("/").json() == body


def test_catalog_lists_available_apps_grouped_by_source(kelso_env, client):
  catalogs = client.get("/catalog").json()["catalogs"]
  assert [c["name"] for c in catalogs] == ["local"]

  apps = catalog_apps(client)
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


@pytest.mark.parametrize("markdown", [False, True], ids=["folder", "cloudflared"])
def test_catalog_reports_loaded_and_manifest_drift(kelso_env, client, jobs, markdown):
  app = "net.klso.cloudflared" if markdown else APP
  if markdown:
    source = Path(__file__).resolve().parents[1] / "apps" / f"{app}.klso.md"
    manifest = kelso_env.local_repo / source.name
    shutil.copyfile(source, manifest)
  else:
    manifest = bundle_manifest(kelso_env)
  assert catalog_apps(client)[app]["state"] == "available"
  assert catalog_apps(client)[app]["manifest_stale"] is False

  finish(client, jobs, "load", {"app": app})
  assert catalog_apps(client)[app]["state"] == "loaded"
  assert catalog_apps(client)[app]["manifest_stale"] is False

  manifest.write_text(manifest.read_text().replace("[app]", "[app]\n# new comment", 1))
  assert catalog_apps(client)[app]["manifest_stale"] is False
  assert "needs_reload" not in client.get(f"/apps/{app}").json()["lists"]
  view = client.get(f"/apps/{app}@local/diff").json()
  assert view["changes"] == []
  assert "+# new comment" in view["text_diff"].splitlines()
  assert view["text_diff"] in kelso_env.run("diff", app).stdout

  manifest.write_text(
    re.sub(
      r"(?m)^display_name\s*=.*",
      'display_name = "Renamed"',
      manifest.read_text(),
      count=1,
    )
  )
  assert catalog_apps(client)[app]["manifest_stale"] is True
  assert "needs_reload" in client.get(f"/apps/{app}").json()["lists"]
  assert (
    client.get(f"/apps/{app}@local/diff").json()["changes"][0]["after"] == "Renamed"
  )

  finish(client, jobs, "load", {"app": app})
  assert catalog_apps(client)[app]["manifest_stale"] is False
  assert "text_diff" not in client.get(f"/apps/{app}@local/diff").json()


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

  assert catalog_apps(client)["broken"] == {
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
    "access": [],
  }


def test_catalog_listing_does_not_create_config_stores(kelso_env, client):
  client.get("/catalog")
  assert not kelso_env.app_logtab(APP).exists()


def test_catalog_config_turns_ready_once_required_values_are_set(kelso_env, client):
  assert kelso_env.run("config", "basic-features", "admin_user=root").returncode == 0
  assert catalog_apps(client)[APP]["configured"] == "ready"


def test_apps_lists_only_loaded(kelso_env, client):
  assert client.get("/apps").json()["apps"] == []

  kelso_env.run("load", "basic-features")
  apps = client.get("/apps").json()["apps"]
  assert [app["app_id"] for app in apps] == [APP]

  app = apps[0]
  assert app["display_name"] == "Basic Features"
  assert app["status"] == "down"
  assert app["state"] == "loaded"
  assert app["volume_count"] == 3
  assert app["containers"] == {"running": 0, "total": 0}
  # admin_user has no default and was never set, so the app cannot start yet.
  assert app["configured"] == "missing"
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

  volumes = by_name(body["volumes"])
  assert set(volumes) == {"config", "cache", "bin"}
  assert volumes["config"]["kind"] == "data"
  assert volumes["bin"]["readonly"] is True
  assert "loaded bundle and app config" in body["backup_note"]
  assert {v["name"]: (v["backup"], v["backup_reason"]) for v in body["volumes"]} == {
    "config": (True, "Persistent data"),
    "cache": (False, "Temporary files"),
    "bin": (True, "Loaded bundle"),
  }
  assert body["volume_bytes"] >= 0

  mounts = by_name(body["units"][0]["volumes"])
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


def test_app_config_request_describes_every_field(kelso_env, client):
  kelso_env.run("load", "basic-features")

  body = client.get(f"/apps/{APP}/config-request").json()
  fields = by_name(body["fields"])
  assert fields["admin_user"]["section"] == "config"
  assert fields["log_level"]["section"] == "advanced"
  assert fields["log_level"]["default"] == "info"
  # admin_pass has `default = "auto"`: kelso generates it, nobody supplies it.
  assert fields["admin_pass"]["required"] is False
  assert body["missing"] == ["admin_user"]


def test_app_config_request_never_projects_a_secret(kelso_env, client):
  kelso_env.start("basic-features", "admin_user=root")

  body = client.get(f"/apps/{APP}/config-request").json()
  config = by_name(body["fields"])
  assert config["admin_pass"]["secret"] is True
  assert config["admin_pass"]["secret_set"] is True
  assert config["admin_pass"]["value"] is None

  assert config["admin_user"]["secret"] is False
  assert config["admin_user"]["value"] == "root"

  secret = ctx().app_store(APP).stored_config("admin_pass").value
  assert secret
  assert secret not in json.dumps(body)


@pytest.mark.parametrize(
  ("method", "path", "status"),
  [
    ("GET", "/apps/nope", 404),
    ("GET", "/apps/not a name!", 404),
    ("DELETE", "/apps", 405),
    ("PUT", "/nope", 404),
    ("GET", "/jobs/deadbeef", 404),
    ("GET", "/apps/basic-features/logs", 404),
    ("GET", "/activity/nope.log", 404),
    ("GET", "/activity/..%2F..%2Fetc%2Fpasswd", 404),
  ],
  ids=[
    "unknown app",
    "invalid app id",
    "method not allowed",
    "unknown path",
    "unknown job",
    "logs of an unloaded app",
    "unknown activity log",
    "activity path traversal",
  ],
)
def test_a_request_for_nothing_is_refused(kelso_env, client, method, path, status):
  assert client.request(method, path).status_code == status


def test_stop_runs_as_a_job(kelso_env, client, jobs):
  kelso_env.start("basic-features", "admin_user=root")
  assert client.get("/apps").json()["apps"][0]["status"] == "ok"

  job = finish(client, jobs, "stop", {"app": "basic-features"})
  assert job["error"] is None
  assert "output" not in job
  assert f"Stopped {APP}" in read_log(job)
  assert job["started_at"] and job["finished_at"]

  assert client.get("/apps").json()["apps"][0]["status"] == "stopped"
  assert client.get(f"/jobs/{job['id']}").json() == job


def test_restart_runs_as_a_job(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=root")
  kelso_env.run("config", APP, "admin_user=alice")
  assert "needs_restart" in client.get(f"/apps/{APP}").json()["lists"]

  job = finish(client, jobs, "restart", {"app": APP})
  assert f"Restarted {APP}" in read_log(job)
  view = client.get(f"/apps/{APP}").json()
  assert view["status"] == "ok"
  assert "needs_restart" not in view["lists"]


def test_load_stops_reloads_and_starts_a_running_app(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=root")
  manifest = bundle_manifest(kelso_env)
  manifest.write_text(manifest.read_text().replace("Basic Features", "Renamed"))

  job = finish(client, jobs, "load", {"app": APP})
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
  manifest = bundle_manifest(kelso_env)
  manifest.write_text(manifest.read_text().replace("Basic Features", "Renamed"))

  job = finish(client, jobs, "load", {"app": APP})
  assert "Restarted" not in read_log(job)
  assert client.get("/apps").json()["apps"][0]["status"] == "down"
  loaded = (kelso_env.run_root / APP / "app_bundle" / "manifest.toml").read_text()
  assert 'display_name = "Renamed"' in loaded
  assert _compose_calls(kelso_env) == []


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


def test_a_job_files_activity_that_the_api_serves(kelso_env, client, jobs):
  job = finish(client, jobs, "load", {"app": "basic-features"})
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

  from kelso.lib.activity import run_state
  from kelso.operations import run

  original = run.reload_app

  def live(app, bundle, ctx):
    logging.getLogger("kelso").info("live line")
    running = [job for job in jobs.list() if job["state"] == "running"]
    assert len(running) == 1
    assert running[0]["log"]
    text = (ctx.config.activity_root / running[0]["log"]).read_text()
    assert "# kelso load" in text
    assert "live line" in text
    assert run_state(text) == "running"
    logging.getLogger("kelso").info("done")

    return original(app, bundle, ctx)

  monkeypatch.setattr(run, "reload_app", live)
  job = jobs.submit("load", {"app": "basic-features"}, started_by="api")
  run_pending(jobs)
  finished = jobs.get(job["id"])
  assert finished is not None
  assert finished["state"] == "done"
  body = (kelso_env.root / "var" / "logs" / finished["log"]).read_text()
  assert "— ok" in body
  assert "live line" in body
  assert "done" in body


def _start_cmd_demo(kelso_env):
  app_dir = kelso_env.local_repo / "cmd-demo.klso"
  app_dir.mkdir()
  (app_dir / "manifest.toml").write_text(
    '[app]\nversion = "1"\nnetwork_mode = "open"\n\n'
    '[run.main]\nimage = "alpine:latest"\n'
    'cmd = ["/bin/sh", "-c", "sleep infinity"]\n\n'
    '[commands.ping]\ncmd = "echo pong"\ndesc = "Print pong"\n'
  )
  kelso_env.run("start", "cmd-demo")


def test_cmd_verb_runs_a_manifest_command_as_a_job(kelso_env, client, jobs):
  _start_cmd_demo(kelso_env)

  job = finish(client, jobs, "cmd", {"app": "cmd-demo", "command": "ping"})
  assert "ping" in read_log(job)
  assert any(
    call[:3] == ["compose", "exec", "main"] for call in kelso_env.docker_calls()
  )

  runs = client.get("/activity?app=cmd-demo").json()["activity"]
  assert runs[0]["verb"] == "cmd"
  assert runs[0]["status"] == "ok"


def test_cmd_verb_forwards_extra_arguments(kelso_env, client, jobs):
  _start_cmd_demo(kelso_env)

  args = {"app": "cmd-demo", "command": "ping", "args": 'extra "two words"'}
  finish(client, jobs, "cmd", args)
  calls = kelso_env.docker_calls()
  execs = [call for call in calls if call[:3] == ["compose", "exec", "main"]]
  assert execs
  assert execs[-1][-3:] == ["ping", "extra", "two words"]


def test_cmd_verb_reports_an_unknown_command(kelso_env, client, jobs):
  kelso_env.start("basic-features", "admin_user=root")
  job = submit(client, jobs, "cmd", {"app": "basic-features", "command": "nope"})
  assert job["state"] == "failed" and "nope" in job["error"]


def test_backups_before_any_are_taken(kelso_env, client):
  body = client.get("/backups").json()
  assert body["backups"] == []
  assert body["last_run"] is None
  assert body["schedule"] is None
  assert body["keep"] == {"daily": 3, "weekly": 2, "monthly": 1, "manual": 5}
  assert len(body["kelso_id"]) == 16


def test_backups_lists_each_app_backup_newest_first(kelso_env, client, jobs):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  finish(client, jobs, "backup", {"app": "ports-demo"})
  body = client.get("/backups").json()
  [row] = body["backups"]
  assert row["app_id"] == "ports-demo"
  assert row["reason"] == "manual"
  assert row["size"] > 0
  assert body["last_run"]["backed_up"] == ["ports-demo"]

  job = finish(
    client, jobs, "delete-backup", {"app": "ports-demo", "backup": row["id"]}
  )
  assert f"Deleted backup {row['id']} of ports-demo" in read_log(job)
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
  job = finish(client, jobs, "restore", {"app": "ports-demo", "backup": backup_id})
  assert "Restored" in read_log(job)


def test_restore_unknown_backup_fails_at_execution(kelso_env, client, jobs):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  assert kelso_env.run("backup", "run", "ports-demo").returncode == 0
  job = submit(client, jobs, "restore", {"app": "ports-demo", "backup": "nope"})
  assert job["state"] == "failed" and "No backup nope" in job["error"]


def _job(verb: str, **args: str) -> dict:
  return {"verb": verb, "args": args, "started_by": BY}


@pytest.mark.parametrize(
  ("body", "expected"),
  [
    ([1, 2], "valid dictionary"),
    ({"args": {"app": "basic-features"}}, "verb: Field required"),
    ({"verb": "stop", "args": {"app": 3}}, "args.app: Input should be a valid str"),
    ({"verb": "stop", "app": "basic-features"}, "app: Extra inputs"),
    ({"verb": "stop", "args": {"app": "x"}}, "started_by: Field required"),
    (
      {"verb": "stop", "args": {"app": "x"}, "started_by": "a b"},
      "Invalid identifier",
    ),
    (_job("up", timeout="nan"), "finite"),
    (_job("up", which="bogus"), "not one of"),
    (_job("down"), "Unknown verb"),
    (_job("stop"), "requires argument"),
    (_job("cmd", app=APP), "command"),
    (
      _job("stop", app="basic-features", bundle="/tmp/evil.klso"),
      "no argument 'bundle'. Accepted arguments: app",
    ),
    (_job("load", app="/etc/passwd"), "No app matching"),
    (_job("load", app="../../etc"), "No app matching"),
    (_job("load", app="tests/fixtures/apps/ports-demo.klso"), "No app matching"),
  ],
  ids=[
    "not an object",
    "no verb",
    "app not a string",
    "args outside args",
    "no started_by",
    "invalid started_by",
    "invalid timeout",
    "invalid group",
    "unknown verb",
    "missing required argument",
    "cmd without a command",
    "undeclared argument",
    "absolute path as app",
    "relative path as app",
    "bundle path as app",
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


def test_host_volumes_round_trip_over_the_api(kelso_env, client):
  fresh = kelso_env.root / "extra-data"
  fresh.mkdir()

  listed = client.get("/host-volumes").json()["host_volumes"]
  assert [v["tag"] for v in listed] == ["media", "other"]

  created = client.post(
    "/host-volumes", json={"tag": "extra", "path": str(fresh), "readonly": True}
  )
  assert created.status_code == 201, created.text
  entry = by_name(created.json()["host_volumes"], "tag")["extra"]
  assert entry["path"] == str(fresh)
  assert entry["readonly"] is True
  assert entry["exists"] is True

  assert "extra" in kelso_env.config.read_text()

  replaced = client.put("/host-volumes/extra", json={"path": str(fresh)})
  assert replaced.status_code == 200
  assert by_name(replaced.json()["host_volumes"], "tag")["extra"]["readonly"] is False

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
  volumes = by_name(body["volumes"])
  assert volumes["config"]["app_id"] == APP
  assert volumes["config"]["kind"] == "data"
  assert volumes["config"]["use"] == "in use"
  assert volumes["config"]["backup"] is True
  assert volumes["config"]["bytes"] is None
  dirs = by_name(body["kelso_dirs"])
  assert set(dirs) == {"repos", "backups", "var"}
  assert all(d["description"] for d in dirs.values())
  assert all(d["bytes"] is None for d in dirs.values())

  media_dir = kelso_env.root / "external-data"
  media_dir.mkdir(exist_ok=True)
  (media_dir / "clip").write_bytes(b"abcd")
  record_volume_sizes(ctx())
  body = client.get("/volumes").json()
  assert by_name(body["volumes"])["config"]["bytes"] == 2
  dirs = by_name(body["kelso_dirs"])
  assert dirs["var"]["bytes"] > 0
  # repos/local holds the fixture bundles, so it is gauged and non-empty.
  assert dirs["repos"]["bytes"] > 0
  media = by_name(client.get("/host-volumes").json()["host_volumes"], "tag")
  assert media["media"]["bytes"] == 4
  roots = by_name(body["volume_roots"], "kind")
  assert set(roots) == {"bulk", "data", "logs", "temp"}
  assert roots["data"]["bytes"] == 2
  assert roots["data"]["device"]
  assert roots["data"]["used"] > 0
  assert roots["data"]["available"] > 0


def test_app_detail_volume_sizes_come_from_gauges(kelso_env, client):
  assert kelso_env.start(APP, "admin_user=root").returncode == 0
  (kelso_env.volumes_root / "data" / APP / "config" / "db.txt").write_text("xyz")

  # Before volume-metrics has run there is no gauge, and no size is invented.
  before = by_name(client.get(f"/apps/{APP}").json()["volumes"])
  assert before["config"]["bytes"] is None

  record_volume_sizes(ctx())

  after = by_name(client.get(f"/apps/{APP}").json()["volumes"])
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

  manifest = bundle_manifest(kelso_env)
  text = manifest.read_text().replace(
    'config = { kind = "data", desc = "persistent app data" }', ""
  )
  manifest.write_text(text.replace('config = "/myapp/config", ', ""))
  assert kelso_env.run("load", APP).returncode == 0

  volumes = by_name(client.get("/volumes").json()["volumes"])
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


def test_app_view_carries_what_a_detail_page_needs(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  body = client.get(f"/apps/{APP}").json()

  unit = body["units"][0]
  assert unit["command"]
  # Placeholders, as the manifest wrote them. The *resolved* environment is
  # AppRunData.config_env and carries secret values; it must never appear.
  assert unit["environment"]["ADMIN_PASS"] == "${admin_pass}"

  assert "security" not in body
  access = by_name(body["access"], "category")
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


def test_setting_config_through_the_api(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0

  updated = client.post(
    f"/apps/{APP}/config-response", json={"values": {"admin_user": "alice"}}
  )
  assert updated.status_code == 200, updated.text
  assert by_name(updated.json()["fields"])["admin_user"]["value"] == "alice"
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
  provider.register_route(RouteSpec(AppID("demo"), 41001, "demo", "kelso.localhost"))
  provider.routes["stray"] = ":80"
  return provider


def test_published_routes_name_their_app(kelso_env, client, noop_routes):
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
  volumes = by_name(client.get("/apps/host-volumes").json()["volumes"])
  assert volumes["hostvol1"]["bind"] == "media"
  assert volumes["hostvol1"]["backup"] is False
  assert "separately" in volumes["hostvol1"]["backup_reason"]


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
  assert catalog_apps(client)[APP]["state"] == "available"
  assert client.get("/apps").json()["apps"] == []

  finish(client, jobs, "load", {"app": APP})
  app = client.get("/apps").json()["apps"][0]
  assert app["state"] == "loaded"
  assert "app_bundle" not in app
  assert catalog_apps(client)[APP]["state"] == "loaded"
  assert app["status"] == "down"

  kelso_env.run("unload", APP, "-y")
  assert client.get("/apps").json()["apps"] == []
  assert catalog_apps(client)[APP]["state"] == "unloaded"

  kelso_env.run("stop", APP)
  kelso_env.run("rm", "--purge", APP, "-y")
  assert client.get("/apps").json()["apps"] == []
  assert catalog_apps(client)[APP]["state"] == "available"


def test_unload_verb_keeps_data_and_config(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=alice")
  data = kelso_env.volumes_root / "data" / APP / "config"
  (data / "app.db").write_text("rows")

  finish(client, jobs, "unload", {"app": APP})
  assert (data / "app.db").read_text() == "rows"
  assert kelso_env.app_logtab(APP).exists()
  assert client.get("/apps").json()["apps"] == []


def test_rm_purge_takes_everything(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=alice")
  kelso_env.run("stop", APP)
  finish(client, jobs, "rm", {"app": APP, "tier": "purge"})
  assert not (kelso_env.volumes_root / "data" / APP).exists()
  assert not kelso_env.app_logtab(APP).exists()


def test_rm_verb_takes_a_tier(kelso_env, client, jobs):
  kelso_env.start(APP, "admin_user=alice")
  kelso_env.run("stop", APP)
  data = kelso_env.volumes_root / "data" / APP / "config"
  (data / "app.db").write_text("rows")

  finish(client, jobs, "rm", {"app": APP, "tier": "reset"})
  assert not data.exists()
  assert not (kelso_env.run_root / APP).exists()
  assert "config/admin_user" in kelso_env.app_logtab(APP).read_text()

  refusal(client, "rm", {"app": APP, "tier": "x"})


def test_config_set_after_a_start_is_pending_until_the_next_one(kelso_env, client):
  kelso_env.start(APP, "admin_user=alice")
  assert "needs_restart" not in client.get(f"/apps/{APP}").json()["lists"]
  kelso_env.run("config", APP, "admin_user=bob")
  assert "needs_restart" in client.get(f"/apps/{APP}").json()["lists"]
  kelso_env.run("restart", APP)
  assert "needs_restart" not in client.get(f"/apps/{APP}").json()["lists"]


def test_a_subdomain_change_is_pending_until_a_start_rederives_routes(
  kelso_env, client
):
  kelso_env.run("start", "routes-demo")
  kelso_env.run("config", "routes-demo", "subdomain=pics")
  assert "needs_restart" in client.get("/apps/routes-demo").json()["lists"]
  kelso_env.run("restart", "routes-demo")
  assert "needs_restart" not in client.get("/apps/routes-demo").json()["lists"]


def test_route_assignment_is_recorded_without_calling_the_provider(
  kelso_env, client, jobs
):
  submit(client, jobs, "load", {"app": "routes-demo"})
  response = client.post(
    "/apps/routes-demo/config-response", json={"values": {"route.main": "web"}}
  )
  assert response.status_code == 200, response.text
  assert "needs_restart" not in client.get("/apps/routes-demo").json()["lists"]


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
  c.metrics_db.record("gauge/host_cpu_used_ratio", 0.9, int(time.time()) - 7200)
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


def test_a_publication_failure_keeps_the_assignment_and_host_port(kelso_env, client):
  from kelso.lib.store import ROUTES_UNPUBLISHED

  assert kelso_env.run("start", "routes-demo").returncode == 0
  host = ctx()
  app = host.resolve_app_id("routes-demo")
  with host.app_lock(app, "test") as store:
    store.set_meta(ROUTES_UNPUBLISHED, "no answer")
  listed = client.get("/apps").json()["apps"][0]
  detail = client.get(f"/apps/{app}").json()
  for view in (listed, detail):
    assert view["publication_error"] == "no answer"
    main = next(route for route in view["routes"] if route["name"] == "main")
    assert main["providers"][0]["url"] == "https://photos.kelso.localhost"
    assert main["host_url"].startswith("http://127.0.0.1:")
    assert main["published_url"] is None
    assert not view["issues"]


def test_app_view_resolves_the_environment_but_never_a_secret(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("config", APP, "admin_user=alice").returncode == 0
  secret = ctx().app_store(APP).stored_config("admin_pass").value
  body = client.get(f"/apps/{APP}").json()

  [unit] = body["units"]
  assert unit["environment"]["ADMIN_USER"] == "${admin_user}"
  assert unit["resolved_environment"]["ADMIN_USER"] == "alice"
  assert unit["resolved_environment"]["ADMIN_PASS"] == "<secret>"
  assert secret not in json.dumps(body)


def test_app_volumes_show_as_their_place_in_the_bundle(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  volumes = by_name(client.get(f"/apps/{APP}").json()["volumes"])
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


def test_fakekelsod_contract_matches_real_kelsod(kelso_env, client):
  import importlib.util

  fake_path = (
    Path(__file__).parent.parent
    / "apps"
    / "net.klso.kelso-ui.klso"
    / "tests"
    / "fakekelsod.py"
  )
  spec = importlib.util.spec_from_file_location("_fakekelsod_contract", fake_path)
  assert spec and spec.loader
  fakekelsod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(fakekelsod)

  assert kelso_env.start("basic-features", "admin_user=root").returncode == 0
  # Check that every GET shape kelso-ui tests against still exists in real kelsod.
  endpoints = [
    ("/version", "/version"),
    ("/apps", "/apps"),
    (f"/apps/{APP}", "/apps/kelso-ui"),
    (f"/apps/{APP}/config-request", "/apps/kelso-ui/config-request"),
    (f"/apps/{APP}/logs", "/apps/kelso-ui/logs"),
    (f"/apps/{APP}/diff", "/apps/kelso-ui/diff"),
    ("/catalog", "/catalog"),
    ("/repos", "/repos"),
    ("/volumes", "/volumes"),
    ("/host-volumes", "/host-volumes"),
    ("/config", "/config"),
    ("/backups", "/backups"),
    ("/gateway-providers", "/gateway-providers"),
    ("/gateway-providers/web/routes", "/gateway-providers/web/routes"),
    ("/cron", "/cron"),
    ("/builtins", "/builtins"),
    ("/cleanup", "/cleanup"),
    ("/activity?limit=2000", "/activity?limit=2000"),
    ("/metrics?prefix=host_&hours=1", "/metrics?prefix=host_&hours=1"),
    ("/host", "/host"),
  ]
  for real_path, fake_path_key in endpoints:
    resp = client.get(real_path)
    assert resp.status_code == 200, f"{real_path}: {resp.status_code} {resp.text}"
    real_body = resp.json()
    fake_body = fakekelsod.GET[fake_path_key]
    assert set(fake_body) <= set(real_body), (
      f"{real_path}: fakekelsod expects keys {sorted(set(fake_body) - set(real_body))} "
      f"missing from real kelsod ({sorted(real_body)})"
    )


def test_the_scheduled_backup_backs_up_everything(kelso_env, client, jobs):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  job = finish(client, jobs, "scheduled-backup", {})
  assert "Backed up kelso's own state" in read_log(job)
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

  finish(client, jobs, "cleanup", {})
  assert client.get("/cleanup").json()["unused"]["items"] == []


def test_cleanup_temp_lists_each_apps_temp_and_whether_it_runs(kelso_env, client, jobs):
  finish(client, jobs, "load", {"app": APP})
  cache = kelso_env.volumes_root / "temp" / APP / "cache"
  (cache / "junk").write_text("x")
  view = client.get("/cleanup").json()
  assert view["temp"]["apps"] == [{"app": APP, "size": None, "running": False}]
  assert view["unused"]["items"] == []

  finish(client, jobs, "cleanup", {"temp": "yes"})
  assert not (cache / "junk").exists()
  assert client.get("/cleanup").json()["temp"]["apps"] == []


def test_builtins_list_kelsos_own_schedule(kelso_env, client, jobs):
  builtins = by_name(client.get("/builtins").json()["builtins"], "verb")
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
  builtins = by_name(client.get("/builtins").json()["builtins"], "verb")
  assert builtins["host-metrics"]["last"]["id"] == job["id"]


def test_log_lines_from_every_unit_come_out_in_time_order():
  from kelso.lib.compose import in_time_order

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


@pytest.mark.parametrize("verb", ["load", "unload", "rm"])
def test_unknown_app_fails_at_execution(kelso_env, client, jobs, verb):
  job = submit(client, jobs, verb, {"app": "nope"})
  assert job["state"] == "failed"
  assert "No app matching" in job["error"]
  assert job["finished_at"]


def test_manifest_diff_matches_cli_and_respects_repo(kelso_env, client):
  assert kelso_env.run("load", APP).returncode == 0
  source = bundle_manifest(kelso_env)
  original = source.read_text()
  source.write_text(original + "\n# just a comment\n")
  assert client.get(f"/apps/{APP}/diff").json()["changes"] == []
  source.write_text(re.sub(r"(?m)^version\s*=.*", 'version = "42.0"', original))
  view = json.loads(kelso_env.run("diff", APP, "--json").stdout)
  assert len(view["changes"]) == 1
  assert view["changes"][0]["path"] == ["app", "version"]
  assert view["changes"][0]["after"] == "42.0"
  assert client.get(f"/apps/{APP}/diff").json() == view
  assert client.get(f"/apps/{APP}@local/diff").json() == view
  assert client.get("/apps/basic-features/diff").json() == view
  assert client.get("/apps/basic-features@local/diff").json() == view
  assert client.get(f"/apps/{APP}@missing/diff").status_code == 400
  extra = kelso_env.root / "other"
  bundle = extra / f"{APP}.klso"
  bundle.mkdir(parents=True)
  (bundle / "manifest.toml").write_text(original)
  with open(kelso_env.config, "a") as config:
    config.write(f'\n[repo.other]\npath = "{extra}"\n')
  assert client.get(f"/apps/{APP}@other/diff").json()["changes"] == []
  assert client.get(f"/apps/{APP}/diff").json() == view
  source.write_text("invalid [")
  assert client.get(f"/apps/{APP}/diff").status_code == 400
  assert kelso_env.run("diff", APP).returncode == 1


def test_restore_preview_and_job_api(kelso_env, client, jobs):
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("config", APP, "admin_user=alice").returncode == 0
  secret = ctx().app_store(APP).stored_config("admin_pass").value
  taken = kelso_env.run("backup", "run", APP)
  assert taken.returncode == 0, taken.stderr
  backup_id = taken.stdout.split("Backup ")[1].split()[0]

  listed = client.get("/backups").json()["backups"]
  assert listed[0]["app_id"] == APP
  assert listed[0]["includes"] == "config"
  assert listed[0]["is_latest_pre_restore"] is False

  source = bundle_manifest(kelso_env)
  original = source.read_text()
  source.write_text(re.sub(r"(?m)^version\s*=.*", 'version = "2.0"', original))
  assert kelso_env.run("update", APP).returncode == 0
  source.write_text(re.sub(r"(?m)^version\s*=.*", 'version = "3.0"', original))

  preview = client.get(f"/backups/basic-features/{backup_id}/preview").json()
  assert preview["app_id"] == APP
  assert preview["backup_id"] == backup_id
  assert preview["current_version"] == "2.0"
  assert preview["target_version"] == "0.1.0"
  assert preview["data_volumes"] == ["config"]
  assert preview["safety_backup"] == "taken"
  assert preview["blockers"] == []
  assert "2.0 → 0.1.0" in preview["text"]
  assert preview["manifest_diff"]["changes"] == [
    {"path": ["app", "version"], "before": "2.0", "after": "0.1.0"}
  ]
  if secret:
    assert secret not in json.dumps(preview)

  (kelso_env.run_root / APP / "app_bundle" / "manifest.toml").write_text("bad = [")
  broken = client.get(f"/backups/{APP}/{backup_id}/preview").json()
  assert broken["manifest_diff"] is None
  assert "unreadable" in broken["manifest_diff_note"]

  job = finish(client, jobs, "restore", {"app": "basic-features", "backup": backup_id})
  log = read_log(job)
  assert f"Restored {APP} from backup {backup_id}" in log
  assert "Safety backup:" in log
  assert f"kelso restore {APP} " in log

  before = len(client.get("/backups").json()["backups"])
  job2 = finish(
    client, jobs, "restore", {"app": APP, "backup": backup_id, "no_backup": "yes"}
  )
  assert f"Restored {APP}" in read_log(job2)
  assert len(client.get("/backups").json()["backups"]) == before

  # Repository failures inside restore jobs are still filed in activity logs.
  backups_dir = kelso_env.root / "backups"
  shutil.rmtree(backups_dir)
  backups_dir.symlink_to(kelso_env.root / "missing-disk")
  failed = submit(client, jobs, "restore", {"app": APP, "backup": backup_id})
  assert failed["state"] == "failed"
  assert failed["log"] is not None
  assert "not there" in read_log(failed)
