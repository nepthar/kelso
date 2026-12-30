import json
import shlex
import shutil

import pytest
import yaml

import kelso
from tests.test_lists import _fail_compose_up

APP = "upd-app"

MANIFEST = """\
[app]
version = "{version}"
network_mode = "open"

[run.main]
image = "alpine:{tag}"
cmd   = ["sleep", "infinity"]
"""


def write_bundle(kelso_env, version: str, tag: str = "latest", app: str = APP) -> None:
  bundle = kelso_env.local_repo / f"{app}.klso"
  bundle.mkdir(exist_ok=True)
  (bundle / "manifest.toml").write_text(MANIFEST.format(version=version, tag=tag))


def docker_calls(kelso_env) -> list[list[str]]:
  lines = kelso_env.docker_log.read_text().splitlines()
  return [json.loads(line)["args"] for line in lines]


def test_update_pulls_first_then_backs_up_and_restarts(kelso_env):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("start", APP).returncode == 0
  write_bundle(kelso_env, "1.1", tag="3.20")
  assert "1.0 (1.1 available)" in kelso_env.run("ps").stdout

  updated = kelso_env.run("update", APP)
  assert updated.returncode == 0, updated.stderr
  assert "Updated upd-app from 1.0 to 1.1" in updated.stdout
  assert "Restarted upd-app" in updated.stdout

  calls = docker_calls(kelso_env)
  pull = next(
    i
    for i, c in enumerate(calls)
    if c[:1] == ["pull"] and c[1].startswith("alpine:3.20@sha256:")
  )
  down = next(i for i, c in enumerate(calls) if c[:2] == ["compose", "down"])
  assert pull < down
  compose = [c for c in calls if c[0] == "compose"]
  assert compose[-1][:3] == ["compose", "up", "-d"]

  listed = kelso_env.run("backup", "list", APP).stdout.splitlines()
  (row,) = [line.split() for line in listed[2:]]
  assert row[2:4] == ["1.0", "update"]
  assert f"backup {row[0]} holds the version it replaced" in updated.stdout
  assert kelso_env.run("ps").stdout.count("available") == 0


def test_update_asks_about_the_incoming_bundle_before_stopping(kelso_env):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("start", APP).returncode == 0
  write_bundle(kelso_env, "2.0")
  path = kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"
  path.write_text(
    path.read_text()
    + """
[config]
city = { desc = "City to display" }
units = { default = "metric" }
token = { secret = true, default = "auto" }

[volumes]
photos = { kind = "host", readonly = true }

[run.main.volumes]
photos = "/photos"
"""
  )

  before = docker_calls(kelso_env)
  refused = kelso_env.run("update", APP, "--human-yes")
  assert refused.returncode != 0
  assert f"kelso config {path.parent} --edit" in refused.stderr
  assert not any(c[0] == "pull" for c in docker_calls(kelso_env)[len(before) :])
  assert not any(c[:2] == ["compose", "down"] for c in docker_calls(kelso_env))
  assert not (kelso_env.root / "backups" / "config").exists()
  assert "running" in kelso_env.run("ps").stdout
  assert kelso_env.run("config", APP, "city").returncode != 0

  asked = kelso_env.run("config", str(path.parent), "--json")
  assert json.loads(asked.stdout)["missing"] == ["city", "volume.photos"]
  (kelso_env.root / "external-data").mkdir()
  saved = kelso_env.run("config", f"{APP}@local", "city=Denver", "volume.photos=media")
  assert saved.returncode == 0, saved.stderr
  assert "kelso restart" not in saved.stderr
  assert kelso_env.run("config", APP, "city").returncode != 0

  updated = kelso_env.run("update", APP, "--human-yes")
  assert updated.returncode == 0, updated.stderr
  assert "holds the version it replaced" in updated.stdout
  assert kelso_env.run("config", APP, "city").stdout.strip() == "Denver"


def test_incoming_routes_leave_loaded_compose_alone(kelso_env):
  write_bundle(kelso_env, "1.0")
  bundle = kelso_env.local_repo / f"{APP}.klso"
  manifest = bundle / "manifest.toml"
  with manifest.open("a") as f:
    f.write('env = { BASE_URL = "${routes.main}" }\n')
    f.write('[adv_config]\nsubdomain = { default = "notes" }\n')
    f.write('[run.main.routes]\nmain = { port = "8080" }\n')
  assert kelso_env.run("config", APP, "route.main=none").returncode == 0
  assert kelso_env.run("load", APP).returncode == 0
  compose = kelso_env.run_root / APP / "compose.yml"
  loaded = compose.read_bytes()
  manifest.write_text(manifest.read_text().replace("alpine:latest", "alpine:3.20"))
  saved = kelso_env.run("config", f"{APP}@local", "route.main=web")
  assert saved.returncode == 0, saved.stderr
  assert compose.read_bytes() == loaded

  manifest.write_text(
    manifest.read_text().replace('"open"', '"restrict"') + 'extra = { port = "8081" }\n'
  )
  saved = kelso_env.run("config", str(bundle), "route.extra=web", "route.main=none")
  assert saved.returncode == 0, saved.stderr
  assert kelso_env.run("config", APP, "route.main").stdout.strip() == "none"
  assert compose.read_bytes() == loaded

  assert kelso_env.run("config", APP, "route.main=web").returncode == 0
  started = kelso_env.run("start", APP)
  assert started.returncode == 0, started.stderr
  assert "https://notes.kelso.localhost" in compose.read_text()
  assert "alpine:latest" in compose.read_text()


def test_config_refuses_another_source_without_suggesting_force(kelso_env):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("load", APP).returncode == 0
  source = kelso_env.local_repo / f"{APP}.klso"
  other = shutil.copytree(source, kelso_env.root / "other" / source.name)
  refused = kelso_env.run("config", str(other), "--json")
  assert refused.returncode != 0
  assert f"kelso config {source}" in refused.stderr
  assert "--force" not in refused.stderr


@pytest.mark.parametrize(
  "items", [("typo",), ("typo=x",), ("a=-", "b=-"), ("--unset", "typo")]
)
def test_config_hints_keep_the_bundle_name(kelso_env, items):
  write_bundle(kelso_env, "1.0")
  source = kelso_env.local_repo / f"{APP}.klso"
  other = shutil.copytree(source, kelso_env.root / "with space" / source.name)
  for target in (f"{APP}@local", str(other)):
    refused = kelso_env.run("config", target, *items)
    assert refused.returncode != 0
    assert f"kelso config {shlex.quote(target)}" in refused.stderr


def test_update_keeps_one_update_backup(kelso_env):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("load", APP).returncode == 0
  for version in ("1.1", "1.2"):
    write_bundle(kelso_env, version)
    assert kelso_env.run("update", APP).returncode == 0
  listed = kelso_env.run("backup", "list", APP).stdout.splitlines()
  assert [line.split()[2] for line in listed[2:]] == ["1.1"]


def test_update_no_backup_skips_it(kelso_env):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("load", APP).returncode == 0
  write_bundle(kelso_env, "1.1")
  updated = kelso_env.run("update", APP, "--no-backup")
  assert updated.returncode == 0, updated.stderr
  assert "holds the version" not in updated.stdout


def test_update_refuses_a_source_that_no_longer_parses(kelso_env):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("start", APP).returncode == 0
  (kelso_env.local_repo / f"{APP}.klso" / "manifest.toml").write_text("[app\n")

  refused = kelso_env.run("update", APP)
  assert refused.returncode == 1
  assert "Nothing changed" in refused.stderr
  assert not (kelso_env.root / "backups" / "config").exists()
  assert not any(c[:2] == ["compose", "down"] for c in docker_calls(kelso_env))
  assert "invalid" in kelso_env.run("repo", "list").stdout


def test_an_update_to_the_same_version_says_it_reloaded(kelso_env):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("load", APP).returncode == 0
  assert kelso_env.run("update", APP, "--no-backup").returncode == 0
  path = kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"
  path.write_text(path.read_text() + 'env = { NOTE = "edited" }\n')
  updated = kelso_env.run("update", APP)
  assert updated.returncode == 0, updated.stderr
  assert "Reloaded upd-app at 1.0: its source changed without a new" in updated.stdout


def test_update_fails_when_the_restarted_app_is_not_healthy(kelso_env, monkeypatch):
  from kelso.lib.docker import KelsoRunUnitStatus
  from kelso.operations import updown

  write_bundle(kelso_env, "1.0")
  manifest = kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"
  with manifest.open("a") as f:
    f.write('[volumes]\nold = { kind = "data" }\n')
  assert kelso_env.run("start", APP).returncode == 0
  write_bundle(kelso_env, "1.1", tag="3.20")

  unhealthy = {
    APP: (
      KelsoRunUnitStatus(
        APP, "main", "cid", f"{APP}-main-1", "running", "Up 5 seconds (unhealthy)"
      ),
    )
  }
  monkeypatch.setattr(updown, "load_kelso_run_unit_status", lambda: unhealthy)

  failed = kelso_env.run("update", APP)
  assert failed.returncode == 1
  assert failed.stderr.count(f"{APP}: Volume old is no longer declared") == 1
  assert "did not become healthy" in failed.stderr
  assert "unhealthy" in failed.stderr
  assert f"kelso restore {APP}" in failed.stderr


def test_update_with_start_starts_a_stopped_app(kelso_env):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("load", APP).returncode == 0
  write_bundle(kelso_env, "1.1", tag="3.20")

  updated = kelso_env.run("update", APP, "--start")
  assert updated.returncode == 0, updated.stderr
  assert f"Started {APP}" in updated.stdout
  assert "running" in kelso_env.run("ps").stdout


@pytest.mark.parametrize("valid", [False, True])
def test_update_all_goes_on_past_an_app_whose_source_is_gone(kelso_env, valid):
  from kelso.lib import activity
  from kelso.lib.config import load_config_file
  from kelso.lib.kelso import KelsoCtx
  from kelso.lib.observations import NEWER_IMAGES

  for app in (APP, "gone-app") if valid else ("gone-app",):
    write_bundle(kelso_env, "1.0", app=app)
    assert kelso_env.run("load", app).returncode == 0
  write_bundle(kelso_env, "1.1")
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  ctx.app_store("gone-app").set_meta(NEWER_IMAGES, ["alpine:latest"])
  shutil.rmtree(kelso_env.local_repo / "gone-app.klso")

  updated = kelso_env.run("update", "--all", "--no-backup")

  assert updated.returncode == 1
  assert "gone-app: " in updated.stderr and "which is gone" in updated.stderr
  assert "does not parse" not in updated.stderr
  assert updated.stderr.count("which is gone") == 1
  runs = activity.list_runs(KelsoCtx(load_config_file(kelso_env.config)), verb="update")
  if not valid:
    assert "1 of 1 apps failed" in updated.stderr
    assert not runs
    return
  assert "Updated upd-app from 1.0 to 1.1" in updated.stdout
  assert "1 of 2 apps failed" in updated.stderr
  [run] = runs
  log = activity.read_run_log(ctx, run["log"])
  assert log.index("which is gone") < log.index("1 of 2 apps failed")


def test_update_of_named_apps_refuses_them_all_when_one_source_is_gone(kelso_env):
  for app in (APP, "gone-app"):
    write_bundle(kelso_env, "1.0", app=app)
    assert kelso_env.run("load", app).returncode == 0
  write_bundle(kelso_env, "1.1")
  shutil.rmtree(kelso_env.local_repo / "gone-app.klso")

  refused = kelso_env.run("update", APP, "gone-app", "--no-backup")

  assert refused.returncode == 1
  assert "Updated" not in refused.stdout


def test_an_update_that_fails_to_load_leaves_the_app_for_the_operator(
  kelso_env, monkeypatch
):
  import importlib

  update = importlib.import_module("kelso.operations.update")
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("start", APP).returncode == 0
  write_bundle(kelso_env, "1.1", tag="3.20")

  def broken(*args, **kwargs):
    raise RuntimeError("disk full")

  with monkeypatch.context() as patch:
    patch.setattr(update, "load", broken)
    failed = kelso_env.run("update", APP, "--no-backup")
  assert failed.returncode == 1

  up = kelso_env.run("up")

  assert "Skipped 1 stopped app: upd-app" in up.stderr
  assert kelso_env.run("list", "failed").stdout.split() == [APP]
  assert " failed " in kelso_env.run("ps").stdout


def test_an_update_whose_start_fails_says_how_to_go_back_and_up_retries(
  kelso_env, monkeypatch
):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("start", APP).returncode == 0
  write_bundle(kelso_env, "1.1", tag="3.20")

  with monkeypatch.context() as patch:
    _fail_compose_up(patch)
    failed = kelso_env.run("update", APP)

  assert failed.returncode == 1
  [name] = [
    line.split()[0]
    for line in kelso_env.run("backup", "list", APP).stdout.splitlines()[2:]
  ]
  assert "no such image\nCheck `kelso logs upd-app`.\n" in failed.stderr
  assert f"To go back, run `kelso stop {APP} && kelso restore {APP} {name}`." in (
    failed.stderr
  )
  before = docker_calls(kelso_env)
  assert kelso_env.run("up").returncode == 0
  assert ["compose", "up", "-d"] in docker_calls(kelso_env)[len(before) :]


@pytest.mark.parametrize("load_first", [["load"], ["start"], ["start", "--dev"]])
def test_an_app_keeps_the_kelso_that_loaded_it_until_updated(
  kelso_env, monkeypatch, load_first
):
  def install(release, source, ref, commit):
    monkeypatch.setattr(kelso, "RELEASE", release)
    monkeypatch.setattr(kelso, "INSTALLED_FROM", source)
    monkeypatch.setattr(kelso, "INSTALLED_REF", ref)
    monkeypatch.setattr(kelso, "INSTALLED_COMMIT", commit)

  def shown():
    compose = yaml.safe_load((kelso_env.run_root / APP / "compose.yml").read_text())
    return compose["services"]["main"]["environment"]["KELSO"]

  write_bundle(kelso_env, "1.0")
  bundle = kelso_env.local_repo / f"{APP}.klso"
  with (bundle / "manifest.toml").open("a") as f:
    f.write(
      'env = { KELSO = "${klso.version} ${klso.source} ${klso.channel} ${klso.commit}" }\n'
    )
  if "--dev" in load_first:
    kelso_env.config.write_text("dev_mode = true\n" + kelso_env.config.read_text())

  install("0.6", "https://git.example/kelso", "main", "a" * 40)
  verb, *flags = load_first
  loaded = kelso_env.run(verb, *flags, str(bundle) if flags else APP)
  assert loaded.returncode == 0, loaded.stderr
  first = f"0.6 https://git.example/kelso main {'a' * 40}"
  assert shown() == first

  install("0.7", None, None, None)
  for verb in ("start", "stop", "start", "restart"):
    ran = kelso_env.run(verb, APP)
    assert ran.returncode == 0, ran.stderr
    assert shown() == first

  updated = kelso_env.run("update", APP)
  assert updated.returncode == 0, updated.stderr
  assert shown() == "0.7   "


def test_manifest_review_before_load_reload_and_update(kelso_env):
  write_bundle(kelso_env, "1.0")
  assert kelso_env.run("load", APP).returncode == 0
  write_bundle(kelso_env, "2.0")
  for verb in ("load", "reload", "update"):
    result = kelso_env.run(verb, APP, tty=True, input="n\n")
    assert result.returncode == 0, result.stderr
    assert '~ app.version = "1.0" → "2.0"' in result.stdout
    assert "Apply these manifest changes" in result.stdout + result.stderr
  assert kelso_env.run("update", APP, "--no-backup", "--human-yes").returncode == 0
  assert "No manifest properties changed" in kelso_env.run("diff", APP).stdout
  result = kelso_env.run("reload", APP, tty=True)
  assert result.returncode == 0, result.stderr
  assert "manifest changes" not in result.stdout + result.stderr


def test_batch_review_includes_changes_even_with_same_access(kelso_env):
  for name in (APP, "other"):
    write_bundle(kelso_env, "1", app=name)
    assert kelso_env.run("load", name).returncode == 0
    write_bundle(kelso_env, "2", app=name)
  result = kelso_env.run("update", "--all", "--human-yes", "--no-backup")
  assert result.returncode == 0, result.stderr
  assert result.stdout.count('~ app.version = "1" → "2"') == 2


def test_diff_shows_optional_properties_and_whole_sections(kelso_env):
  write_bundle(kelso_env, "1")
  assert kelso_env.run("load", APP).returncode == 0
  source = kelso_env.local_repo / f"{APP}.klso" / "manifest.toml"
  source.write_text(
    source.read_text().split("cmd   =")[0] + 'cpus = 0.5\n[volumes.web]\nkind = "app"\n'
  )
  result = kelso_env.run("diff", APP)
  assert result.returncode == 0, result.stderr
  assert '- run.main.cmd = ["sleep", "infinity"]' in result.stdout
  assert "+ run.main.cpus = 0.5" in result.stdout
  volume = json.loads(result.stdout.split("+ volumes.web = ")[1])
  assert volume["readonly"] is True and volume["src"] == "web"
  loaded = kelso_env.run_root / APP / "app_bundle" / "manifest.toml"
  loaded.write_text("invalid [")
  assert kelso_env.run("diff", APP, "--json").returncode == 1
