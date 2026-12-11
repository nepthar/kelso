import json
import os
import re
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

import kelso.cli.system.init
import kelso.daemon.server
import kelso.lib.config
import kelso.lib.doctor
import kelso.lib.git
import kelso.lib.lifecycle.run
import kelso.lib.service
from kelso.lib import activity, lifecycle, recovery
from kelso.lib.apps import AppID, read_app_actions, read_last_app_action
from kelso.lib.bundle import scan_bundles
from kelso.lib.config import VAR_DIRS, VOLUME_KINDS, load_config, load_config_file
from kelso.lib.docker import DockerError, DockerReturn
from kelso.lib.doctor import STALE_METRICS_SECONDS, Finding, diagnose, kelsod_problems
from kelso.lib.gateways import GatewayProviderUnreachable
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.load import LoadTarget, load_source
from kelso.lib.repo import Repo, parse_github_url
from kelso.lib.store import ROUTES_UNPUBLISHED
from kelso.lib.util import refuse_root

BASIC = "net.klso.basic-features"


# --- lifecycle -------------------------------------------------------------


def _ps_row(stdout: str, app_id: str) -> list[str]:
  return next(line for line in stdout.splitlines() if line.startswith(app_id)).split()


def test_start_materializes_compose_and_port_state(kelso_env):
  result = kelso_env.run("start", "ports-demo")

  assert result.returncode == 0, result.stderr
  compose = yaml.safe_load(
    (kelso_env.run_root / "ports-demo" / "compose.yml").read_text()
  )
  assert compose["name"] == "ports-demo"
  assert compose["services"]["main"]["ports"] == [
    "127.0.0.1:41000:8080",
    "127.0.0.1:9000:80",
  ]

  db = kelso_env.read_db()
  web = db["routes"]["ports-demo"]["web"]
  admin = db["routes"]["ports-demo"]["admin"]
  assert web["host_port"] == 41000
  assert web["scheme"] == "http"
  assert admin["host_port"] == 9000
  assert "publish" not in admin


def test_start_ps_stop_tracks_docker_reality(kelso_env):
  catalog = kelso_env.run("repo", "list")
  assert catalog.returncode == 0, catalog.stderr
  assert "ports-demo" in catalog.stdout

  not_loaded = kelso_env.run("ps")
  assert not_loaded.returncode == 0
  assert "ports-demo" not in not_loaded.stdout

  started = kelso_env.run("start", "ports-demo")
  assert started.returncode == 0, started.stderr
  assert "Running ports-demo" in started.stdout
  assert "Containers:  main, image=alpine:latest" in started.stdout
  assert "main:8080 <- http://127.0.0.1:41000" in started.stdout
  assert "kelso logs -f ports-demo" in started.stdout

  concise = kelso_env.run("ps")
  assert concise.returncode == 0, concise.stderr
  assert concise.stdout.splitlines()[0].split() == [
    "APP_ID",
    "STATUS",
    "CONFIG",
    "VOLUMES",
    "LAST_ACTION",
    "VERSION",
  ]
  assert _ps_row(concise.stdout, "ports-demo") == [
    "ports-demo",
    "running",
    "ready",
    "0",
    "started",
    "0.1.0",
  ]

  stopped = kelso_env.run("stop", "ports-demo")
  assert stopped.returncode == 0, stopped.stderr

  assert _ps_row(kelso_env.run("ps").stdout, "ports-demo") == [
    "ports-demo",
    "stopped",
    "ready",
    "0",
    "stopped",
    "0.1.0",
  ]

  calls = [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]
  assert ["compose", "up", "-d"] in calls
  assert ["compose", "down"] in calls


def test_start_receipt_uses_route_address_for_local_urls(kelso_env):
  kelso_env.set_route_address("10.0.0.5")
  started = kelso_env.run("start", "ports-demo")
  assert started.returncode == 0, started.stderr
  assert "http://10.0.0.5:41000" in started.stdout
  assert "http://127.0.0.1:41000" not in started.stdout


def test_start_refuses_when_route_address_is_not_on_this_host(kelso_env, monkeypatch):
  monkeypatch.setattr("kelso.lib.run_layout.address_on_host", lambda address: False)
  kelso_env.set_route_address("100.64.1.2")
  refused = kelso_env.run("start", "ports-demo")
  assert refused.returncode == 1
  assert "route_address 100.64.1.2 is not an address on this host" in refused.stderr


def test_start_receipt_prefers_link_address_for_local_urls(kelso_env):
  kelso_env.set_route_address("10.0.0.5", link_address="10.0.0.7")
  started = kelso_env.run("start", "ports-demo")
  assert started.returncode == 0, started.stderr
  assert "http://10.0.0.7:41000" in started.stdout
  assert "10.0.0.5" not in started.stdout


def test_rm_removes_run_state_configuration_and_managed_volumes(kelso_env):
  started = kelso_env.start(BASIC, "admin_user=alice")
  assert started.returncode == 0, started.stderr
  assert (kelso_env.run_root / BASIC).is_dir()
  assert (kelso_env.volumes_root / "data" / BASIC / "config").is_dir()
  assert (kelso_env.volumes_root / "temp" / BASIC / "cache").is_dir()

  kelso_env.run("stop", BASIC)
  removed = kelso_env.run("rm", "--purge", BASIC, "-y")
  assert removed.returncode == 0, removed.stderr

  assert not (kelso_env.run_root / BASIC).exists()
  assert not kelso_env.app_logtab(BASIC).exists()
  assert not (kelso_env.volumes_root / "data" / BASIC).exists()
  assert not (kelso_env.volumes_root / "temp" / BASIC).exists()
  assert BASIC not in kelso_env.read_db().get("routes", {})


def test_rm_leaves_the_catalog_entry_alone(kelso_env):
  app_id = "ports-demo"
  bundle = kelso_env.local_repo / f"{app_id}.klso"
  assert kelso_env.run("start", app_id).returncode == 0
  assert kelso_env.run("stop", app_id).returncode == 0

  kelso_env.run("stop", app_id)
  assert kelso_env.run("rm", "--purge", app_id, "-y").returncode == 0
  assert not (kelso_env.run_root / app_id).exists()
  assert bundle.is_dir()


def test_status_app_shows_live_state_for_an_loaded_app(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  inspected = kelso_env.run("status", "ports-demo")
  assert inspected.returncode == 0, inspected.stderr
  assert "State:       running" in inspected.stdout
  assert "Containers:  main: running\n" in inspected.stdout
  assert "main:8080 <- http://127.0.0.1:41000" in inspected.stdout
  assert "Note:" not in inspected.stdout
  # The rest waits for --all.
  assert "Access Card" not in inspected.stdout
  assert "Last action:" not in inspected.stdout

  everything = kelso_env.run("status", "ports-demo", "--all")
  assert everything.returncode == 0, everything.stderr
  assert "Containers:  main: running, image=alpine:latest" in everything.stdout
  assert "main:8080 <- http://127.0.0.1:41000" in everything.stdout
  assert "Access Card" in everything.stdout
  assert "kelso logs -f ports-demo" in everything.stdout
  assert "Last action:" in everything.stdout
  assert "subdomain: ports" in everything.stdout


def test_catalog_shows_available_apps_ps_hides_until_loaded(kelso_env):
  app_id = "ports-demo"
  catalog = kelso_env.run("repo", "list")
  assert any(line.startswith(app_id) for line in catalog.stdout.splitlines())

  ps = kelso_env.run("ps")
  assert app_id not in ps.stdout

  # Unloaded apps have no run/ copy; inspect a path instead of the catalog id.
  bundle = kelso_env.local_repo / f"{app_id}.klso"
  inspected = kelso_env.run("status", str(bundle))
  assert inspected.returncode == 0, inspected.stderr


def test_status_app_shows_config_status(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0

  before = kelso_env.run("status", BASIC, "--all")
  assert before.returncode == 0, before.stderr
  assert "admin_user: (required)" in before.stdout
  assert "admin_pass: (secret)" in before.stdout

  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0
  after = kelso_env.run("status", BASIC, "--all")
  assert after.returncode == 0, after.stderr
  assert "admin_user: alice" in after.stdout
  assert "admin_pass: (secret)" in after.stdout


def test_status_app_notes_when_the_source_manifest_has_drifted(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  source = kelso_env.local_repo / f"{BASIC}.klso" / "manifest.toml"
  source.write_text(source.read_text() + "\n# edited after loading\n")

  inspected = kelso_env.run("status", BASIC)
  assert inspected.returncode == 0, inspected.stderr
  assert "Note:" in inspected.stdout
  assert (
    f"manifest has changed, `kelso load {BASIC}` may be required to "
    f"reflect changes" in inspected.stdout
  )


def test_status_app_by_path_shows_declared_config_without_loading(kelso_env):
  bundle = kelso_env.local_repo / f"{BASIC}.klso"
  inspected = kelso_env.run("status", str(bundle), "--all")
  assert inspected.returncode == 0, inspected.stderr
  assert "admin_user: (required)" in inspected.stdout
  assert "admin_pass: (secret)" in inspected.stdout
  assert not kelso_env.app_logtab(BASIC).exists()
  assert "Note:" not in inspected.stdout
  assert "Last action:" not in inspected.stdout
  assert "State:" not in inspected.stdout


def test_status_app_shows_who_made_the_app_and_where_to_read_more(kelso_env):
  bundle = kelso_env.local_repo / "about-demo.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(
    """\
[app]
version      = "2.0"
description  = "Does a thing"
author       = "Jordan Parker <jordan@parker.sh>"
url          = "https://example.com/help"
network_mode = "open"

[run.main]
image = "alpine:latest"
"""
  )
  inspected = kelso_env.run("status", str(bundle), "--all")
  assert inspected.returncode == 0, inspected.stderr
  lines = [line.split(None, 1) for line in inspected.stdout.splitlines()[2:6]]
  assert lines == [
    ["Version:", "2.0"],
    ["About:", "Does a thing"],
    ["Author:", "Jordan Parker <jordan@parker.sh>"],
    ["URL:", "https://example.com/help"],
  ]


def test_logs_accepts_native_flags_before_app(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  # Fake docker ignores unknown compose args; success means argparse accepted order.
  result = kelso_env.run("logs", "-f", "--tail", "10", "ports-demo")
  assert result.returncode == 0, result.stderr
  calls = [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]
  assert ["compose", "logs", "--follow", "--tail", "10"] in calls


def test_start_asks_before_loading_unmodelled_compose_keys(kelso_env):
  app = kelso_env.local_repo / "privileged-demo.klso"
  app.mkdir()
  (app / "manifest.toml").write_text(
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine:latest"
compose = { privileged = true }
"""
  )

  declined = kelso_env.run("start", "privileged-demo", input="n\n", tty=True)
  assert declined.returncode == 0, declined.stderr
  assert "Nothing started." in declined.stdout
  assert not (kelso_env.run_root / "privileged-demo").exists()

  refused = kelso_env.run("start", "privileged-demo")
  assert refused.returncode == 2
  assert "--human-yes" in refused.stderr

  started = kelso_env.run("start", "privileged-demo", "--human-yes")
  assert started.returncode == 0, started.stderr


# --- commands --------------------------------------------------------------


KELSO_RUN = ["/bin/sh", "-c", 'echo pong "$@"']


def test_cmd_lists_and_runs_manifest_commands(kelso_env):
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
desc = "Print pong"

[commands.argv]
cmd = "echo hello"
desc = "Another command"
"""
  )

  assert kelso_env.run("start", "cmd-demo").returncode == 0

  listed = kelso_env.run("cmd", "cmd-demo")
  assert listed.returncode == 0, listed.stderr
  assert listed.stdout.splitlines()[0].split() == [
    "COMMAND",
    "DESCRIPTION",
    "RUN_UNIT",
  ]
  assert "ping" in listed.stdout
  assert "Print pong" in listed.stdout
  assert "argv" in listed.stdout

  ran = kelso_env.run("cmd", "cmd-demo", "ping", "extra")
  assert ran.returncode == 0, ran.stderr
  calls = [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]
  # Every command goes through the unit's /kelso/shell.sh; test_compose.py
  # covers what `kelso` does there.
  assert ["compose", "exec", "main", *KELSO_RUN, "ping", "extra"] in calls


def test_cmd_uses_run_when_container_is_stopped(kelso_env):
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

  not_loaded = kelso_env.run("cmd", "cmd-demo")
  assert not_loaded.returncode == 1
  assert "not loaded" in not_loaded.stderr

  assert kelso_env.run("load", "cmd-demo").returncode == 0
  one_off = kelso_env.run("cmd", "cmd-demo", "ping", "extra")
  assert one_off.returncode == 0, one_off.stderr
  calls = [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]
  assert [
    "compose",
    "run",
    "--rm",
    "--no-deps",
    "main",
    *KELSO_RUN,
    "ping",
    "extra",
  ] in calls

  assert kelso_env.run("start", "cmd-demo").returncode == 0
  missing = kelso_env.run("cmd", "cmd-demo", "nope")
  assert missing.returncode == 1
  assert "Unknown command 'nope'" in missing.stderr
  assert "kelso cmd cmd-demo" in missing.stderr


# --- refusals --------------------------------------------------------------


def test_invalid_manifest_is_rejected_before_start(kelso_env):
  app = kelso_env.local_repo / "invalid-mount.klso"
  app.mkdir()
  (app / "manifest.toml").write_text(
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
volumes = { missing = "/data" }
"""
  )

  result = kelso_env.run("start", "invalid-mount")

  assert result.returncode == 1
  assert "volume 'missing' is not declared" in result.stderr
  assert not (kelso_env.run_root / "invalid-mount").exists()


def test_start_unknown_id_errors(kelso_env):
  result = kelso_env.run("start", "nope")
  assert result.returncode == 1
  assert "No app matching" in result.stderr


def test_start_invalid_path_arg_errors(kelso_env):
  not_bundle = kelso_env.root / "not-a-bundle"
  not_bundle.mkdir()
  bad_suffix = kelso_env.run("start", str(not_bundle))
  assert bad_suffix.returncode == 1
  assert "must end in .klso" in bad_suffix.stderr

  no_manifest = kelso_env.root / "empty.klso"
  no_manifest.mkdir()
  missing = kelso_env.run("start", str(no_manifest))
  assert missing.returncode == 1
  assert "missing manifest.toml" in missing.stderr

  absent = kelso_env.run("start", "./nope.klso")
  assert absent.returncode == 1
  assert "not a directory" in absent.stderr

  assert not (kelso_env.run_root / "empty").exists()


def test_start_by_path_from_arbitrary_dir(kelso_env):
  app_id = "ports-demo"
  elsewhere = kelso_env.root / "elsewhere" / f"{app_id}.klso"
  shutil.copytree(kelso_env.local_repo / f"{app_id}.klso", elsewhere)
  shutil.rmtree(kelso_env.local_repo / f"{app_id}.klso")

  started = kelso_env.run("start", str(elsewhere))
  assert started.returncode == 0, started.stderr
  # A bundle named by path belongs to no repo, so nothing is added to one.
  assert not (kelso_env.local_repo / f"{app_id}.klso").exists()
  assert kelso_env.app_logtab(app_id).read_text().count(str(elsewhere.resolve()))

  stopped = kelso_env.run("stop", app_id)
  assert stopped.returncode == 0, stopped.stderr
  assert kelso_env.run("start", str(elsewhere)).returncode == 0


def test_start_from_a_conflicting_path_is_refused(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  assert kelso_env.run("stop", app_id).returncode == 0

  other = kelso_env.root / "elsewhere" / f"{app_id}.klso"
  shutil.copytree(kelso_env.local_repo / f"{app_id}.klso", other)

  result = kelso_env.run("start", str(other))
  assert result.returncode == 1
  assert "previously loaded from" in result.stderr


def test_missing_run_directory_with_container_refuses_lifecycle(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  shutil.rmtree(kelso_env.run_root / app_id)

  problems = _diagnose(kelso_env).problems
  assert Finding(app_id, "run directory missing") in problems
  assert Finding(app_id, "manual container recovery required") in problems

  for command in (("stop",), ("rm", "--purge", "-y")):
    refused = kelso_env.run(*command, app_id)
    assert refused.returncode == 1
    assert "fake-container" in refused.stderr

  # Port claims survive a refused rm; nothing is purged.
  assert app_id in kelso_env.read_db().get("routes", {})
  assert kelso_env.docker_state.exists()


def test_an_app_loaded_from_a_path_reloads_from_it_by_id(kelso_env):
  elsewhere = kelso_env.root / "elsewhere" / "ports-demo.klso"
  shutil.copytree(kelso_env.local_repo / "ports-demo.klso", elsewhere)
  shutil.rmtree(kelso_env.local_repo / "ports-demo.klso")
  assert kelso_env.run("load", str(elsewhere)).returncode == 0

  manifest = elsewhere / "manifest.toml"
  manifest.write_text(manifest.read_text() + "\n# edited at the source\n")
  loaded = kelso_env.run("load", "ports-demo")
  assert loaded.returncode == 0, loaded.stderr
  copy = kelso_env.run_root / "ports-demo" / "app_bundle" / "manifest.toml"
  assert "# edited at the source" in copy.read_text()

  shutil.rmtree(elsewhere)
  gone = kelso_env.run("load", "ports-demo")
  assert gone.returncode != 0
  assert "No bundle found for ports-demo" in gone.stderr


def test_an_app_loaded_from_a_path_starts_by_id_after_rm(kelso_env):
  elsewhere = kelso_env.root / "elsewhere" / "ports-demo.klso"
  shutil.move(kelso_env.local_repo / "ports-demo.klso", elsewhere)
  assert kelso_env.run("load", str(elsewhere)).returncode == 0
  assert kelso_env.run("rm", "--yes", "ports-demo").returncode == 0

  started = kelso_env.run("start", "ports-demo")
  assert started.returncode == 0, started.stderr


def test_a_repo_bundle_loaded_by_its_path_starts_by_id(kelso_env):
  bundle = kelso_env.local_repo / "ports-demo.klso"
  assert kelso_env.run("load", str(bundle)).returncode == 0
  started = kelso_env.run("start", "ports-demo")
  assert started.returncode == 0, started.stderr


def test_doctor_accepts_an_app_loaded_from_outside_every_repo(kelso_env, tmp_path):
  bundle = tmp_path / "elsewhere" / "ports-demo.klso"
  shutil.copytree(kelso_env.local_repo / "ports-demo.klso", bundle)
  shutil.rmtree(kelso_env.local_repo / "ports-demo.klso")
  assert kelso_env.run("load", str(bundle)).returncode == 0

  assert _diagnose(kelso_env).healthy

  shutil.rmtree(bundle)
  assert _diagnose(kelso_env).problems == (
    Finding("ports-demo", f"app bundle missing, was: {bundle}"),
  )


def test_removed_app_bundle_remains_runnable_from_the_loaded_copy(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  shutil.rmtree(kelso_env.local_repo / f"{app_id}.klso")

  missing = f"app bundle missing, was: {kelso_env.local_repo / f'{app_id}.klso'}"
  assert Finding(app_id, missing) in _diagnose(kelso_env).problems

  stopped = kelso_env.run("stop", app_id)
  assert stopped.returncode == 0, stopped.stderr

  restarted = kelso_env.run("start", app_id)
  assert restarted.returncode == 0, restarted.stderr

  reloaded = kelso_env.run("load", app_id)
  assert reloaded.returncode == 1
  assert f"No bundle found for {app_id}" in reloaded.stderr


def test_load_of_a_running_app_picks_up_a_changed_manifest_and_restarts(
  kelso_env,
):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  manifest = kelso_env.local_repo / f"{app_id}.klso" / "manifest.toml"
  manifest.write_text(manifest.read_text().replace("Ports Demo", "Renamed"))

  loaded = kelso_env.run("load", app_id)
  assert loaded.returncode == 0, loaded.stderr
  assert f"Restarted {app_id}" in loaded.stdout

  loaded = (kelso_env.run_root / app_id / "app_bundle" / "manifest.toml").read_text()
  assert "Renamed" in loaded
  assert _ps_row(kelso_env.run("ps").stdout, app_id)[1] == "running"


def test_load_refuses_a_new_version_and_names_update(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  manifest = kelso_env.local_repo / f"{app_id}.klso" / "manifest.toml"
  manifest.write_text(manifest.read_text().replace("0.1.0", "0.2.0"))

  refused = kelso_env.run("load", app_id)

  assert refused.returncode == 1
  assert "loaded at version 0.1.0, and this would load 0.2.0" in refused.stderr
  assert f"kelso update {app_id}" in refused.stderr
  loaded = (kelso_env.run_root / app_id / "app_bundle" / "manifest.toml").read_text()
  assert "0.1.0" in loaded
  assert not (kelso_env.run_root / app_id / ".app_bundle.incoming").exists()
  # Refused before anything was stopped.
  assert _ps_row(kelso_env.run("ps").stdout, app_id)[1] == "running"


def test_load_of_a_stopped_app_does_not_start_it(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("load", app_id).returncode == 0

  loaded = kelso_env.run("load", app_id)
  assert loaded.returncode == 0, loaded.stderr
  assert f"Start it with: kelso start {app_id}" in loaded.stdout
  assert _ps_row(kelso_env.run("ps").stdout, app_id)[1] == "down"


def test_load_says_where_the_bundle_came_from(kelso_env):
  app_id = "ports-demo"
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  entry = ctx.inventory.bundle(AppID(app_id))

  loaded = kelso_env.run("load", app_id)
  assert loaded.returncode == 0, loaded.stderr
  assert f"\n  from repo local: {entry.path}\n" in loaded.stdout

  # A bundle named by path belongs to no repo: the path is the whole answer.
  by_path = kelso_env.run("load", "--force", str(entry.path))
  assert by_path.returncode == 0, by_path.stderr
  assert f"\n  from {entry.path}\n" in by_path.stdout


def test_a_load_from_a_mirrored_repo_names_the_remote_and_commit(tmp_path):
  remote = parse_github_url("github://nepthar/kelso/apps@main")
  repo = Repo("staples", tmp_path / "apps", "github", remote, tmp_path)
  ctx = SimpleNamespace(
    config=SimpleNamespace(repos={"staples": repo}),
    kelso_db=SimpleNamespace(get_repo_state=lambda name: {"sha": "0123456789abcdef"}),
  )
  bundle = tmp_path / "apps" / "x.klso"
  target = LoadTarget(AppID("x"), None, "staples")
  assert load_source(target, bundle, ctx) == (
    f"repo staples (github://nepthar/kelso/apps@main at 01234567): {bundle}"
  )


def test_load_names_the_config_a_start_still_needs(kelso_env):
  loaded = kelso_env.run("load", BASIC)
  assert loaded.returncode == 0, loaded.stderr
  last = loaded.stdout.splitlines()[-1]
  assert f"kelso config {BASIC} admin_user=<value>" in loaded.stdout
  assert last == f"Then start it with: kelso start {BASIC}"

  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0
  again = kelso_env.run("load", BASIC)
  assert again.stdout.splitlines()[-1] == f"Start it with: kelso start {BASIC}"


def test_a_reload_of_a_stopped_app_shows_no_routes(kelso_env):
  first = kelso_env.run("load", "routes-demo")
  assert first.returncode == 0, first.stderr
  assert "Routes:" not in first.stdout

  again = kelso_env.run("load", "routes-demo")
  assert again.returncode == 0, again.stderr
  assert "Routes:" not in again.stdout
  assert again.stdout.splitlines()[-1] == "Start it with: kelso start routes-demo"


# --- config ----------------------------------------------------------------


def test_config_before_loading_reads_the_bundle(kelso_env):
  listed = kelso_env.run("config", BASIC)
  assert listed.returncode == 0, listed.stderr
  assert "admin_user" in listed.stdout

  early = kelso_env.run("config", BASIC, "admin_user=alice")
  assert early.returncode == 0, early.stderr

  assert kelso_env.run("load", BASIC).returncode == 0
  kept = kelso_env.run("config", BASIC, "admin_user")
  assert kept.stdout.strip() == "alice"


def test_config_edit_fills_the_form_and_writes_what_was_entered(kelso_env):
  edited = kelso_env.run(
    "config", BASIC, "--edit", input="\nalice\nn\nn\ns\n", tty=True
  )

  assert edited.returncode == 0, edited.stderr
  assert "Set admin_user" in edited.stdout
  assert kelso_env.run("config", BASIC, "admin_user").stdout.strip() == "alice"


def test_config_edit_writes_nothing_when_cancelled(kelso_env):
  cancelled = kelso_env.run(
    "config", BASIC, "--edit", input="\nalice\nn\nn\nq\n", tty=True
  )

  assert cancelled.returncode == 0, cancelled.stderr
  assert "No changes" in cancelled.stdout
  assert kelso_env.run("config", BASIC, "admin_user").returncode == 1


def test_binding_before_loading_applies_at_the_first_start(kelso_env):
  app_id = "host-volumes"
  host_path = kelso_env.root / "external-data"
  host_path.mkdir()

  bound = kelso_env.run("config", app_id, "volume.hostvol1=media")
  assert bound.returncode == 0, bound.stderr

  assert kelso_env.run("start", app_id).returncode == 0
  link = kelso_env.run_root / app_id / "volumes" / "host" / "hostvol1"
  assert link.resolve() == host_path


def test_config_of_a_loaded_app_reads_the_run_copy(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0

  manifest = kelso_env.local_repo / f"{BASIC}.klso" / "manifest.toml"
  manifest.write_text(
    manifest.read_text().replace("[volumes]", "since_loading = {}\n\n[volumes]")
  )
  # The source now declares it; the loaded app does not.
  assert (
    "since_loading" in kelso_env.run("status", str(manifest.parent), "--all").stdout
  )
  assert "since_loading" not in kelso_env.run("config", BASIC).stdout

  refused = kelso_env.run("config", BASIC, "since_loading=x")
  assert refused.returncode == 1
  assert "no config named 'since_loading'" in refused.stderr


def test_config_refuses_an_app_it_has_no_manifest_for(kelso_env):
  gone = kelso_env.run("config", "no-such-app")
  assert gone.returncode == 1
  assert "No app matching" in gone.stderr


def test_assigning_a_route_before_load_is_recorded(kelso_env):
  assigned = kelso_env.run("config", "routes-demo", "route.main=web")
  assert assigned.returncode == 0, assigned.stderr
  assert assigned.stdout.startswith("Set route.main\n")

  ctx = KelsoCtx(load_config_file(kelso_env.config))
  assert ctx.app_store("routes-demo").get_route_assignment("main") == ["web"]


def test_a_route_published_through_two_providers_is_reachable_at_both(kelso_env):
  with open(kelso_env.config, "a") as f:
    f.write('\n[gateway_provider.lan]\nkind = "noop"\ndomain = "lan.test"\n')

  assigned = kelso_env.run("config", "routes-demo", "route.main=lan,web")
  assert assigned.returncode == 0, assigned.stderr
  listed = kelso_env.run("config", "routes-demo")
  assert re.search(r"^main\s+lan, web\b", listed.stdout, re.M), listed.stdout

  started = kelso_env.run("start", "routes-demo")
  assert started.returncode == 0, started.stderr
  line = next(ln for ln in started.stdout.splitlines() if ".lan.test" in ln)
  assert re.search(r"<- https://\S+\.lan\.test, https://\S+\.kelso\.localhost", line)


@pytest.mark.parametrize(
  "routes, error",
  [
    (["main=web,none"], "or none alone"),
    (["main=web", "main=web"], "route.main given more than once"),
  ],
)
def test_a_bad_set_of_gateway_providers_is_refused(kelso_env, routes, error):
  args = [f"route.{route}" for route in routes]
  refused = kelso_env.run("config", "routes-demo", *args)
  assert refused.returncode == 1
  assert error in refused.stderr
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  assert ctx.app_store("routes-demo").get_route_assignment("main") is None


def test_config_set_secret(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0

  password = "hunter2"
  inline = kelso_env.run("config", BASIC, f"admin_pass={password}")
  assert inline.returncode == 1
  assert "admin_pass=-" in inline.stderr
  two = kelso_env.run("config", BASIC, "admin_pass=-", "admin_user=-", input="x")
  assert two.returncode == 1
  assert "Only one NAME=-" in two.stderr

  stored = kelso_env.run("config", BASIC, "admin_pass=-", input=password)
  assert stored.returncode == 0, stored.stderr

  got = kelso_env.run("config", BASIC, "admin_pass")
  assert got.returncode == 0, got.stderr
  assert got.stdout.strip() == "set"

  revealed = kelso_env.run("secret", "reveal", BASIC, "admin_pass")
  assert revealed.returncode == 0, revealed.stderr
  assert revealed.stdout.strip() == password

  listed = kelso_env.run("config", BASIC)
  assert listed.returncode == 0, listed.stderr
  assert password not in listed.stdout
  assert "(set)" in listed.stdout


def test_config_set_on_a_running_app_says_to_restart(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  result = kelso_env.run("config", BASIC, "admin_user=bob")
  assert result.returncode == 0, result.stderr
  assert f"Takes effect on restart: kelso restart {BASIC}" in result.stderr
  assert _ps_row(kelso_env.run("ps").stdout, BASIC)[2] == "restart"

  restarted = kelso_env.run("restart", BASIC)
  assert restarted.returncode == 0, restarted.stderr
  assert restarted.stdout.splitlines()[0] == f"Restarted {BASIC}"
  assert _ps_row(kelso_env.run("ps").stdout, BASIC)[2] == "ready"
  assert kelso_env.run("config", BASIC, "admin_user").stdout.strip() == "bob"


def test_config_set_on_a_stopped_app_says_nothing_more(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  result = kelso_env.run("config", BASIC, "admin_user=bob")
  assert result.returncode == 0, result.stderr
  assert "restart" not in result.stderr
  assert "kelso load" not in result.stderr
  assert _ps_row(kelso_env.run("ps").stdout, BASIC)[2] == "ready"


def test_start_rederives_routes_changed_since_the_load(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("load", app_id).returncode == 0
  assert kelso_env.read_db()["routes"][app_id]["web"]["subdomain"] == "web-ports"

  result = kelso_env.run("config", app_id, "subdomain=lab")
  assert result.returncode == 0, result.stderr
  assert "kelso load" not in result.stderr

  started = kelso_env.run("start", app_id)
  assert started.returncode == 0, started.stderr
  assert "kelso load" not in started.stderr
  assert kelso_env.read_db()["routes"][app_id]["web"]["subdomain"] == "web-lab"
  assert kelso_env.read_db()["routes"][app_id]["admin"]["subdomain"] == "admin-lab"


def test_restart_of_a_stopped_app_just_starts_it(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "admin_user=bob").returncode == 0
  result = kelso_env.run("restart", BASIC)
  assert result.returncode == 0, result.stderr
  assert _ps_row(kelso_env.run("ps").stdout, BASIC)[1] == "running"


def test_restart_of_an_unloaded_app_is_refused(kelso_env):
  result = kelso_env.run("restart", BASIC)
  assert result.returncode != 0
  assert f"kelso start {BASIC}" in result.stderr


def test_config_set_subdomain_overrides_the_manifest(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  assert kelso_env.read_db()["routes"][app_id]["web"]["subdomain"] == "web-ports"

  # Accepted while running, and applied by the next start, not right away.
  set_result = kelso_env.run("config", app_id, "subdomain=lab")
  assert set_result.returncode == 0, set_result.stderr
  assert f"kelso restart {app_id}" in set_result.stderr
  assert kelso_env.read_db()["routes"][app_id]["web"]["subdomain"] == "web-ports"

  got = kelso_env.run("config", app_id, "subdomain")
  assert got.stdout.strip() == "lab"

  assert kelso_env.run("load", app_id).returncode == 0
  assert kelso_env.read_db()["routes"][app_id]["web"]["subdomain"] == "web-lab"
  assert kelso_env.read_db()["routes"][app_id]["admin"]["subdomain"] == "admin-lab"

  listed = kelso_env.run("config", app_id)
  assert listed.returncode == 0, listed.stderr
  assert "subdomain" in listed.stdout
  assert "lab" in listed.stdout


def test_config_set_subdomain_rejects_a_dotted_name(kelso_env):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  result = kelso_env.run("config", "ports-demo", "subdomain=foo.bar")
  assert result.returncode == 1
  assert "foo.bar" in result.stderr
  assert "no periods" in result.stderr


@pytest.mark.parametrize("value", ["6", "apps", "Network"])
def test_config_set_refuses_a_run_group_that_does_not_exist(kelso_env, value):
  result = kelso_env.run("config", "ports-demo", f"run_group={value}")
  assert result.returncode == 1
  assert "run_group must be one of: always, service" in result.stderr
  assert kelso_env.run("config", "ports-demo", "run_group").stdout == "app\n"


def test_config_lists_app_options_in_their_own_section(kelso_env):
  listed = kelso_env.run("config", "ports-demo")
  assert listed.returncode == 0, listed.stderr
  options = listed.stdout.split("App options:")[1]
  assert "run_group" in options
  # ports-demo declares subdomain itself, so it sits with the app's own config.
  assert "subdomain" not in options


def test_a_host_secret_is_encrypted_listed_revealed_and_unset(kelso_env):
  route_key = "gateway_provider.nginx_proxy_manager.password"
  other_key = "backup.api_key"
  route_password = "correct horse battery staple"

  stored = kelso_env.run("secret", "set", route_key, input=f"{route_password}\n")
  assert stored.returncode == 0, stored.stderr
  other = kelso_env.run("secret", "set", other_key, input="backup-secret")
  assert other.returncode == 0, other.stderr

  db = kelso_env.read_db()
  encrypted = db["system"]["secrets"][route_key]
  assert encrypted != route_password
  assert route_password not in encrypted

  listed = kelso_env.run("secret")
  assert listed.returncode == 0, listed.stderr
  assert _secret_rows(listed.stdout) == {other_key: "set", route_key: "set"}
  assert route_password not in listed.stdout
  assert "backup-secret" not in listed.stdout
  revealed = kelso_env.run("secret", "reveal", route_key)
  assert revealed.stdout == f"{route_password}\n"

  unset = kelso_env.run("secret", "unset", route_key)
  assert unset.returncode == 0, unset.stderr
  assert _secret_rows(kelso_env.run("secret").stdout) == {other_key: "set"}

  old_command = kelso_env.run("provider", "set-password")
  assert old_command.returncode == 2
  assert "invalid choice" in old_command.stderr


def _secret_rows(stdout: str) -> dict[str, str]:
  body = stdout.split("\n\n")[0].splitlines()[2:]
  return {line.split()[0]: line.split()[1] for line in body}


def _with_npm_provider(kelso_env) -> str:
  kelso_env.set_route_address("10.0.0.5")
  text = kelso_env.config.read_text()
  kelso_env.config.write_text(
    text + "\n[gateway_provider.lan]\n"
    'kind = "nginx_proxy_manager"\n'
    'domain = "home.lan"\n'
    "[gateway_provider.lan.args]\n"
    'endpoint = "http://npm:81"\n'
    'email = "admin@home.lan"\n'
    'password_secret = "gateway_provider.lan.password"\n'
  )
  return "gateway_provider.lan.password"


def test_a_secret_config_names_is_listed_as_missing_until_set(kelso_env):
  name = _with_npm_provider(kelso_env)

  listed = kelso_env.run("secret")
  assert listed.returncode == 0, listed.stderr
  assert _secret_rows(listed.stdout) == {name: "missing"}
  assert "gateway_provider.lan.args.password_secret" in listed.stdout
  assert "`kelso secret set <name>`" in listed.stdout

  # The name alone reads the value from stdin when it is not a terminal.
  stored = kelso_env.run("secret", "set", name, input="hunter2\n")
  assert stored.returncode == 0, stored.stderr
  assert f"Set host secret {name!r}" in stored.stdout
  again = kelso_env.run("secret", "set", name, input="hunter3\n")
  assert f"Replaced host secret {name!r}" in again.stdout

  listed = kelso_env.run("secret").stdout
  assert _secret_rows(listed) == {name: "set"}
  assert "missing" not in listed
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  assert ctx.kelso_db.get_secret(name) == "hunter3"


def test_doctor_names_a_secret_config_needs_but_kelso_lacks(kelso_env):
  name = _with_npm_provider(kelso_env)
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  found = [
    p for p in _diagnose(kelso_env).problems if p.subject == "gateway_provider.lan"
  ]
  assert len(found) == 1
  assert f"`kelso secret set {name}`" in found[0].message

  ctx.kelso_db.set_secret(name, "hunter2")
  assert not [
    p for p in _diagnose(kelso_env).problems if p.subject == "gateway_provider.lan"
  ]


@pytest.mark.parametrize(
  "args, stdin, error",
  [
    (["unset", "nope"], "", "No host secret 'nope'"),
    (["set", "empty"], "", "No value given for 'empty'"),
    (["reveal", "nope"], "", "No host secret 'nope'"),
  ],
)
def test_a_secret_change_that_cannot_apply_is_refused(kelso_env, args, stdin, error):
  refused = kelso_env.run("secret", *args, input=stdin)
  assert refused.returncode == 1
  assert error in refused.stderr
  assert kelso_env.read_db().get("system", {}).get("secrets", {}) == {}


def test_host_bind_one_shot_via_start(kelso_env):
  app_id = "host-volumes"
  blocked = kelso_env.run("start", app_id)
  assert blocked.returncode == 1
  assert "Bind with `kelso config host-volumes volume.hostvol1=" in blocked.stderr

  host_path = kelso_env.root / "external-data"
  host_path.mkdir()
  started = kelso_env.start(app_id, "volume.hostvol1=media")
  assert started.returncode == 0, started.stderr
  link = kelso_env.run_root / app_id / "volumes" / "host" / "hostvol1"
  assert link.is_symlink()
  assert link.resolve() == host_path


def test_host_links_belong_to_the_run_not_the_load(kelso_env):
  app_id = "host-volumes"
  host_path = kelso_env.root / "external-data"
  host_path.mkdir()
  host_root = kelso_env.run_root / app_id / "volumes" / "host"
  link = host_root / "hostvol1"

  assert kelso_env.run("load", app_id).returncode == 0
  assert not host_root.exists(), "loading has no business linking somebody's data"

  bound = kelso_env.run("config", app_id, "volume.hostvol1=media")
  assert bound.returncode == 0, bound.stderr
  assert not host_root.exists()

  started = kelso_env.run("start", app_id)
  assert started.returncode == 0, started.stderr
  assert link.is_symlink()
  assert link.resolve() == host_path

  assert kelso_env.run("stop", app_id).returncode == 0
  assert not host_root.exists()
  assert host_path.is_dir(), "unlinking must not touch what was linked to"


def test_reloading_leaves_the_binds_alone(kelso_env):
  app_id = "host-volumes"
  host_path = kelso_env.root / "external-data"
  host_path.mkdir()
  assert kelso_env.start(app_id, "volume.hostvol1=media").returncode == 0
  assert kelso_env.run("stop", app_id).returncode == 0

  assert kelso_env.run("load", app_id).returncode == 0
  assert kelso_env.run("start", app_id).returncode == 0
  link = kelso_env.run_root / app_id / "volumes" / "host" / "hostvol1"
  assert link.resolve() == host_path


def test_rebinding_takes_effect_at_the_next_start(kelso_env):
  app_id = "host-volumes"
  first = kelso_env.root / "external-data"
  second = kelso_env.root / "other-data"
  first.mkdir()
  second.mkdir()
  assert kelso_env.start(app_id, "volume.hostvol1=media").returncode == 0

  link = kelso_env.run_root / app_id / "volumes" / "host" / "hostvol1"
  rebound = kelso_env.run("config", app_id, "volume.hostvol1=other")
  assert rebound.returncode == 0, rebound.stderr
  assert f"kelso restart {app_id}" in rebound.stderr
  assert link.resolve() == first, "a running app's links must not move"

  assert kelso_env.run("stop", app_id).returncode == 0
  assert kelso_env.run("start", app_id).returncode == 0
  assert link.resolve() == second
  assert first.is_dir()


def test_start_replaces_whatever_is_in_the_host_directory(kelso_env):
  app_id = "host-volumes"
  host_path = kelso_env.root / "external-data"
  host_path.mkdir()
  assert kelso_env.run("load", app_id).returncode == 0
  assert kelso_env.run("config", app_id, "volume.hostvol1=media").returncode == 0

  link = kelso_env.run_root / app_id / "volumes" / "host" / "hostvol1"
  link.mkdir(parents=True)  # what docker left behind

  assert kelso_env.run("start", app_id).returncode == 0
  assert link.is_symlink()
  assert link.resolve() == host_path

  assert kelso_env.run("stop", app_id).returncode == 0
  link.parent.mkdir(parents=True, exist_ok=True)
  link.symlink_to(kelso_env.root)  # a link from some earlier bind

  assert kelso_env.run("start", app_id).returncode == 0
  assert link.resolve() == host_path


def test_start_refuses_when_a_bound_path_has_gone(kelso_env):
  app_id = "host-volumes"
  host_path = kelso_env.root / "external-data"
  host_path.mkdir()
  assert kelso_env.start(app_id, "volume.hostvol1=media").returncode == 0
  assert kelso_env.run("stop", app_id).returncode == 0

  shutil.rmtree(host_path)

  blocked = kelso_env.run("start", app_id)
  assert blocked.returncode == 1
  assert "path does not exist" in blocked.stderr
  assert str(host_path) in blocked.stderr
  assert not host_path.exists(), "a failed start must not recreate the host path"

  # The bind is still on file, so putting the path back is the whole fix.
  host_path.mkdir()
  assert kelso_env.run("start", app_id).returncode == 0


def test_missing_host_volume_path_blocks_load(kelso_env):
  app_id = "host-volumes"
  host_path = kelso_env.root / "external-data"
  host_path.mkdir()
  assert kelso_env.start(app_id, "volume.hostvol1=media").returncode == 0
  assert kelso_env.run("stop", app_id).returncode == 0

  shutil.rmtree(host_path)
  blocked = kelso_env.run("load", app_id)
  assert blocked.returncode == 1
  assert "path does not exist" in blocked.stderr
  assert str(host_path) in blocked.stderr


def test_host_volume_may_be_a_file(kelso_env):
  app_id = "host-volumes"
  host_path = kelso_env.root / "external-data"
  host_path.write_text("just a file")

  started = kelso_env.start(app_id, "volume.hostvol1=media")
  assert started.returncode == 0, started.stderr
  link = kelso_env.run_root / app_id / "volumes" / "host" / "hostvol1"
  assert link.is_symlink()
  assert link.resolve() == host_path
  assert link.resolve().is_file()


def test_require_mount_refuses_unmounted_path(kelso_env):
  with open(kelso_env.config, "a") as f:
    f.write('\n[host_volume.nfs]\npath = "external-data"\nrequire_mount = true\n')
  host_path = kelso_env.root / "external-data"
  host_path.mkdir()

  assert kelso_env.run("load", "host-volumes").returncode == 0
  refused = kelso_env.run("config", "host-volumes", "volume.hostvol1=nfs")
  assert refused.returncode == 1
  assert "not mounted" in refused.stderr


def test_require_mount_blocks_load_when_unmounted(kelso_env):
  # Bind against a real mount first (/), then retarget the tag at an ordinary
  # directory so reloading sees require_mount fail through ConfigIssue.
  with open(kelso_env.config, "a") as f:
    f.write('\n[host_volume.rootfs]\npath = "/"\nrequire_mount = true\n')

  assert kelso_env.run("load", "host-volumes").returncode == 0
  assert (
    kelso_env.run("config", "host-volumes", "volume.hostvol1=rootfs").returncode == 0
  )

  # Rewrite the same tag to a non-mount path without clearing the bind.
  config_text = kelso_env.config.read_text()
  kelso_env.config.write_text(
    config_text.replace('path = "/"', 'path = "external-data"')
  )
  (kelso_env.root / "external-data").mkdir(exist_ok=True)

  blocked = kelso_env.run("load", "host-volumes")
  assert blocked.returncode == 1
  assert "not mounted" in blocked.stderr


def test_readonly_host_volume_refuses_writable_app_volume(kelso_env):
  with open(kelso_env.config, "a") as f:
    f.write('\n[host_volume.ro_media]\npath = "ro-data"\nreadonly = true\n')
  (kelso_env.root / "ro-data").mkdir()

  assert kelso_env.run("load", "host-volumes").returncode == 0
  refused = kelso_env.run("config", "host-volumes", "volume.hostvol1=ro_media")
  assert refused.returncode == 1
  assert "readonly" in refused.stderr


# --- start blockers --------------------------------------------------------


def test_missing_secret_blocks_start_with_recovery_command(kelso_env):
  app_id = "needs-secret"
  app = kelso_env.local_repo / f"{app_id}.klso"
  app.mkdir()
  (app / "manifest.toml").write_text(
    """\
[app]
version = "1"
network_mode = "open"

[config]
api_key = { secret = true }

[run.main]
image = "alpine:latest"
cmd = ["true"]
"""
  )

  blocked = kelso_env.run("start", app_id)
  assert blocked.returncode == 1
  assert "Set with `kelso config needs-secret api_key=-`" in blocked.stderr
  assert (kelso_env.run_root / app_id).is_dir()

  needs_config_row = _ps_row(kelso_env.run("ps").stdout, app_id)
  assert needs_config_row[:4] == [app_id, "down", "missing", "0"]

  configured = kelso_env.run("config", app_id, "api_key=-", input="sekrit")
  assert configured.returncode == 0, configured.stderr
  started = kelso_env.run("start", app_id)
  assert started.returncode == 0, started.stderr


def test_a_required_non_secret_value_blocks_start_and_shows_as_missing_config(
  kelso_env,
):
  app_id = "needs-value"
  app = kelso_env.local_repo / f"{app_id}.klso"
  app.mkdir()
  (app / "manifest.toml").write_text(
    """\
[app]
version = "1"
network_mode = "open"

[config]
hostname = {}

[run.main]
image = "alpine:latest"
cmd = ["true"]
"""
  )

  blocked = kelso_env.run("start", app_id)
  assert blocked.returncode == 1
  assert "hostname is unset and no default specified" in blocked.stderr
  assert "Set with `kelso config needs-value hostname=<value>`" in blocked.stderr
  # load() materializes before start_blockers are judged, so the run dir
  # exists; what must not have happened is the container starting.
  calls = [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]
  assert ["compose", "up", "-d"] not in calls

  row = _ps_row(kelso_env.run("ps").stdout, app_id)
  assert row[:4] == [app_id, "down", "missing", "0"]

  assert kelso_env.run("config", app_id, "hostname=box").returncode == 0
  assert kelso_env.run("start", app_id).returncode == 0


# --- ps status accuracy ----------------------------------------------------
#
# `start` establishes preconditions before it judges readiness: load() generates
# config defaults and reallocates every route, *then* evaluates blockers. `ps`
# calls load_run_data() with neither having run, so anything start repairs itself
# must not be reported as something the operator has to fix.


def test_ps_reports_config_readiness_and_volume_count(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  row = _ps_row(kelso_env.run("ps").stdout, BASIC)
  assert row[1:4] == ["down", "missing", "3"]

  # Complete now; the next start reads it, so nothing is pending while stopped.
  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0
  row = _ps_row(kelso_env.run("ps").stdout, BASIC)
  assert row[1:4] == ["down", "ready", "3"]

  assert kelso_env.run("load", BASIC).returncode == 0
  row = _ps_row(kelso_env.run("ps").stdout, BASIC)
  assert row[1:4] == ["down", "ready", "3"]


def test_unallocated_routes_are_not_reported_as_missing_config(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  assert kelso_env.run("stop", app_id).returncode == 0

  # Route rows gone while the run dir survives -- the pre-start allocation state.
  KelsoCtx(load_config_file(kelso_env.config)).kelso_db.clear_routes(app_id)
  assert (kelso_env.run_root / app_id / "compose.yml").is_file()

  listed = kelso_env.run("ps")
  assert listed.returncode == 0, listed.stderr
  assert _ps_row(listed.stdout, app_id)[2] == "ready"

  # ...and it is genuinely startable, configuring nothing.
  assert kelso_env.run("start", app_id).returncode == 0


def test_an_unmet_bind_is_reported_as_missing_config(kelso_env):
  app_id = "host-volumes"
  host_path = kelso_env.root / "external-data"
  host_path.mkdir()
  assert kelso_env.run("load", app_id).returncode == 0
  assert kelso_env.run("config", app_id, "volume.hostvol1=media").returncode == 0
  assert kelso_env.run("start", app_id).returncode == 0
  assert kelso_env.run("stop", app_id).returncode == 0

  shutil.rmtree(host_path)

  listed = kelso_env.run("ps")
  assert listed.returncode == 0, listed.stderr
  assert _ps_row(listed.stdout, app_id)[2] == "missing"


def test_an_unloadable_app_is_not_reported_as_missing_config(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  assert kelso_env.run("stop", app_id).returncode == 0

  (kelso_env.run_root / app_id / "app_bundle" / "manifest.toml").write_text(
    "not toml {["
  )

  listed = kelso_env.run("ps")
  assert listed.returncode == 0, listed.stderr
  row = _ps_row(listed.stdout, app_id)
  assert row[1:4] == ["stopped", "broken", "manifest"]
  assert "missing" not in row


# --- doctor ----------------------------------------------------------------


def test_doctor_reports_a_dangling_volume_root_and_lists_no_others(kelso_env):
  bulk = kelso_env.root.parent / "nas" / "bulk"
  bulk.mkdir(parents=True)
  (kelso_env.volumes_root / "bulk").symlink_to(bulk)
  (kelso_env.volumes_root / "logs").symlink_to(kelso_env.root.parent / "gone")

  prognosis = _diagnose(kelso_env)
  assert [f.subject for f in prognosis.problems] == ["volumes logs"]
  assert prognosis.warnings == ()


def test_doctor_says_only_that_all_is_well(kelso_env):
  result = kelso_env.run("doctor")
  assert result.returncode == 0, result.stdout
  assert result.stdout == "No problems found\n"


def test_doctor_json_carries_each_finding_and_still_exits_1(kelso_env):
  (kelso_env.volumes_root / "logs").symlink_to(kelso_env.root.parent / "gone")

  result = kelso_env.run("doctor", "--json")

  assert result.returncode == 1
  found = json.loads(result.stdout)
  assert found["warnings"] == []
  assert [f["subject"] for f in found["problems"]] == ["volumes logs"]
  assert "which does not exist" in found["problems"][0]["message"]


def test_doctor_json_on_a_healthy_host_is_two_empty_lists(kelso_env):
  result = kelso_env.run("doctor", "--json")
  assert result.returncode == 0
  assert json.loads(result.stdout) == {"problems": [], "warnings": []}


def test_doctor_warns_when_the_host_cannot_enforce_a_memory_limit(
  kelso_env, monkeypatch
):
  real = kelso.lib.doctor.docker_run_command

  def docker(cmd, **kwargs):
    if cmd == ["info"]:
      return DockerReturn(returncode=0, data=[{"MemoryLimit": False}])
    return real(cmd, **kwargs)

  monkeypatch.setattr(kelso.lib.doctor, "docker_run_command", docker)

  prognosis = _diagnose(kelso_env)

  assert prognosis.problems == ()
  assert [f.subject for f in prognosis.warnings] == ["memory limits"]
  assert "cgroup_enable=memory" in prognosis.warnings[0].message


def test_doctor_reports_orphaned_routes(kelso_env):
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

  ps = kelso_env.run("ps", "-a")
  assert _ps_row(ps.stdout, "io.example.abandoned")[1:4] == ["available", "-", "-"]

  prognosis = _diagnose(kelso_env)
  assert prognosis.healthy
  assert prognosis.warnings == (
    Finding(
      "io.example.abandoned", "orphaned route allocation; `kelso cleanup` releases it"
    ),
  )


def test_ps_says_running_and_adds_what_a_healthcheck_says(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  container = {
    "app_id": "ports-demo",
    "run_unit": "main",
    "id": "c",
    "state": "running",
  }

  kelso_env.set_containers([{**container, "status": "Up 2 minutes (healthy)"}])
  assert "running (healthy)" in kelso_env.run("ps").stdout

  kelso_env.set_containers([{**container, "status": "Up 2 minutes (unhealthy)"}])
  assert "running (degraded)" in kelso_env.run("ps").stdout


def test_doctor_exposes_mixed_container_states(kelso_env):
  app_id = "io.example.docker-only"
  kelso_env.set_containers(
    [
      {
        "app_id": app_id,
        "run_unit": "main",
        "id": "running-container",
        "state": "running",
      },
      {
        "app_id": app_id,
        "run_unit": "worker",
        "id": "exited-container",
        "state": "exited",
      },
    ]
  )

  prognosis = _diagnose(kelso_env)
  assert Finding(app_id, "mixed container states") in prognosis.warnings
  assert Finding(app_id, "mixed container states") not in prognosis.problems


def test_doctor_reports_a_started_app_with_nothing_running(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  assert not _diagnose(kelso_env).problems
  kelso_env.set_containers([])

  prognosis = _diagnose(kelso_env)
  assert (
    Finding(
      "ports-demo", "should be running but is not; `kelso start ports-demo` says why"
    )
    in prognosis.problems
  )


def test_doctor_lists_problems_then_warnings(kelso_env):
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

  logs = kelso_env.volumes_root / "logs"
  logs.symlink_to(kelso_env.root.parent / "gone")

  result = kelso_env.run("doctor")
  assert result.returncode == 1
  assert result.stdout == (
    "Problems:\n"
    f"  volumes logs: {logs} links to {kelso_env.root.parent / 'gone'}, which "
    "does not exist. Apps with logs volumes will not load or start until it does.\n"
    "Warnings:\n"
    "  io.example.abandoned: orphaned route allocation; `kelso cleanup` releases it\n"
  )


def test_doctor_reports_a_loaded_manifest_that_no_longer_parses(kelso_env):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  ctx.loaded_paths("ports-demo").manifest_path.write_text("not = [valid")

  (problem,) = _diagnose(kelso_env).problems
  assert problem.subject == "ports-demo"
  assert "loaded manifest no longer parses" in problem.message
  assert "`kelso load ports-demo`" in problem.message


def test_a_loaded_manifest_that_no_longer_parses_is_named_until_reloaded(kelso_env):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  ctx.loaded_paths("ports-demo").manifest_path.write_text("not = [valid")

  listed = kelso_env.run("ps")
  assert listed.returncode == 0, listed.stderr
  assert "broken manifest" in listed.stdout
  assert "`kelso load ports-demo`" in listed.stderr
  for command in (["status", "ports-demo"], ["config", "ports-demo"]):
    refused = kelso_env.run(*command)
    assert refused.returncode == 1
    assert "loaded manifest no longer parses" in refused.stderr

  assert kelso_env.run("load", "ports-demo").returncode == 0
  assert "broken manifest" not in kelso_env.run("ps").stdout


def test_doctor_reports_kelsod_not_listening(kelso_env):
  (problem,) = kelsod_problems(KelsoCtx(load_config_file(kelso_env.config)))
  assert "nothing is listening on" in problem.message
  assert "sudo systemctl start kelsod" in problem.message


def test_doctor_reports_kelsod_metrics_gone_stale(kelso_env, monkeypatch):
  monkeypatch.setattr(kelso.lib.doctor, "_listening", lambda path: True)
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  (problem,) = kelsod_problems(ctx)
  assert "scheduler is stuck" in problem.message

  ctx.record_gauge("host_cpu_used_ratio", 0.1)
  assert kelsod_problems(ctx) == []

  later = time.time() + STALE_METRICS_SECONDS + 1
  monkeypatch.setattr(kelso.lib.doctor.time, "time", lambda: later)
  assert kelsod_problems(ctx) != []


def _diagnose(kelso_env):
  return diagnose(KelsoCtx(load_config_file(kelso_env.config)))


# --- gateway provider --------------------------------------------------------
#
# The provider is stubbed here. Registering against a real Nginx Proxy Manager
# is a live test; what these pin down is *when* kelso calls it.


class _RecordingGatewayProvider:
  def __init__(self, owners: dict[str, str] | None = None):
    self.registered = []
    self.unregistered = []
    self._owners = owners or {}

  def register_route(self, route):
    self.registered.append(
      (route.app, route.port, route.subdomain, route.domain, route.scheme)
    )
    self._owners[route.subdomain] = route.app

  def unregister_route(self, subdomain, domain):
    self.unregistered.append((subdomain, domain))
    self._owners.pop(subdomain, None)

  def route_owners(self):
    return self._owners


@pytest.fixture
def stub_provider(monkeypatch):
  def load(owners: dict[str, str] | None = None) -> _RecordingGatewayProvider:
    provider = _RecordingGatewayProvider(owners)
    monkeypatch.setattr(
      "kelso.lib.lifecycle.routes.get_gateway_provider",
      lambda ctx, tag: provider,
    )
    monkeypatch.setattr("kelso.lib.kelso.load_kelso_run_unit_status", lambda: {})
    return provider

  return load


def test_duplicate_fqdn_is_rejected_before_compose_up(
  kelso_env, monkeypatch, stub_provider
):
  # Provider already owns photos.* under another app -- start must refuse
  # before compose.
  provider = stub_provider({"photos": "other-routes", "api-photos": "other-routes"})
  docker_calls = []
  monkeypatch.setattr(
    "kelso.lib.lifecycle.run.docker_run_command",
    lambda args, **kwargs: docker_calls.append(args) or "",
  )
  ctx = KelsoCtx(load_config_file(kelso_env.config))

  app = ctx.resolve_app_id("routes-demo")
  lifecycle.load(app, ctx.inventory.bundle(app).path, ctx)

  start_ctx = KelsoCtx(load_config_file(kelso_env.config))
  with pytest.raises(ValueError, match="already owned"):
    lifecycle.start(app, start_ctx, start_ctx.inventory.bundle(app).path)
  assert provider.registered == []
  assert ["compose", "up", "-d"] not in docker_calls


def test_an_unreachable_gateway_provider_does_not_stop_a_start(
  kelso_env, monkeypatch, stub_provider, caplog
):
  provider = stub_provider()
  provider.route_owners = Mock(side_effect=GatewayProviderUnreachable("no answer"))
  docker_calls = []
  monkeypatch.setattr(
    "kelso.lib.lifecycle.run.docker_run_command",
    lambda args, **kwargs: docker_calls.append(args) or "",
  )
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  app = ctx.resolve_app_id("routes-demo")
  lifecycle.load(app, ctx.inventory.bundle(app).path, ctx)

  ctx = KelsoCtx(load_config_file(kelso_env.config))
  lifecycle.start(app, ctx, ctx.inventory.bundle(app).path)

  assert ["compose", "up", "-d"] in docker_calls
  assert provider.registered == []
  assert read_last_app_action(app, ctx) == "started"
  assert "routes are not published: no answer" in caplog.text
  assert ctx.app_store(app).get_meta(ROUTES_UNPUBLISHED) == "no answer"

  provider.route_owners = Mock(return_value={})
  lifecycle.start(app, ctx, ctx.inventory.bundle(app).path)
  assert provider.registered
  assert ctx.app_store(app).get_meta(ROUTES_UNPUBLISHED) is None


def test_doctor_warns_about_a_running_app_whose_routes_are_not_published(kelso_env):
  assert kelso_env.run("load", "routes-demo").returncode == 0
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  app = ctx.resolve_app_id("routes-demo")
  ctx.app_store(app).set_meta(ROUTES_UNPUBLISHED, "no answer")
  kelso_env.set_containers(
    [{"app_id": app, "run_unit": "main", "id": "c1", "state": "running"}]
  )

  warned = [w.message for w in _diagnose(kelso_env).warnings if w.subject == app]

  assert any("routes are not published: no answer" in m for m in warned)


def _started_routes_demo(monkeypatch, kelso_env, stub_provider, owners=None):
  provider = stub_provider(owners)
  monkeypatch.setattr(
    "kelso.lib.lifecycle.run.docker_run_command",
    lambda args, **kwargs: "",
  )
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  app = ctx.resolve_app_id("routes-demo")
  lifecycle.load(app, ctx.inventory.bundle(app).path, ctx)
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  lifecycle.start(app, ctx, ctx.inventory.bundle(app).path)
  return provider, app


ROUTES_DEMO_PUBLISHED = [
  ("photos", "kelso.localhost"),
  ("api-photos", "kelso.localhost"),
]


def test_stop_leaves_routes_published(kelso_env, monkeypatch, stub_provider):
  provider, app = _started_routes_demo(monkeypatch, kelso_env, stub_provider)
  lifecycle.stop(app, KelsoCtx(load_config_file(kelso_env.config)))
  assert provider.unregistered == []


def test_reload_takes_routes_down_then_publishes_them_again(
  kelso_env, monkeypatch, stub_provider
):
  provider, app = _started_routes_demo(monkeypatch, kelso_env, stub_provider)
  provider.registered.clear()
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  lifecycle.reload_app(app, ctx.inventory.bundle(app).path, ctx)
  assert provider.unregistered == ROUTES_DEMO_PUBLISHED
  assert provider.registered == []  # Stopped, so back on its next start.

  ctx = KelsoCtx(load_config_file(kelso_env.config))
  lifecycle.start(app, ctx)
  assert [r[2] for r in provider.registered] == ["photos", "api-photos"]


def test_unload_uses_loaded_state_when_bundle_is_missing(
  kelso_env, monkeypatch, stub_provider
):
  provider, app = _started_routes_demo(monkeypatch, kelso_env, stub_provider)
  shutil.rmtree(kelso_env.local_repo / "routes-demo.klso")
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  lifecycle.rm(lifecycle.removal_plan(app, ctx, mode=lifecycle.UNLOAD), ctx)
  assert provider.unregistered == ROUTES_DEMO_PUBLISHED


def test_reload_unpublishes_from_the_provider_a_route_was_loaded_with(
  kelso_env, monkeypatch
):
  kelso_env.config.write_text(
    kelso_env.config.read_text()
    + '\n[gateway_provider.other]\nkind = "noop"\ndomain = "other.example"\n'
  )
  providers = {"web": _RecordingGatewayProvider(), "other": _RecordingGatewayProvider()}
  monkeypatch.setattr(
    "kelso.lib.lifecycle.routes.get_gateway_provider", lambda ctx, tag: providers[tag]
  )
  monkeypatch.setattr("kelso.lib.kelso.load_kelso_run_unit_status", lambda: {})
  monkeypatch.setattr(
    "kelso.lib.lifecycle.run.docker_run_command", lambda args, **kwargs: ""
  )

  ctx = KelsoCtx(load_config_file(kelso_env.config))
  app = ctx.resolve_app_id("routes-demo")
  lifecycle.load(app, ctx.inventory.bundle(app).path, ctx)
  lifecycle.start(app, ctx)
  assert [r[2] for r in providers["web"].registered] == ["photos", "api-photos"]

  spec = ctx.loaded_spec(app)
  lifecycle.assign_route(spec, "main", "other", ctx)
  lifecycle.reload_app(app, ctx.inventory.bundle(app).path, ctx)
  assert ("photos", "kelso.localhost") in providers["web"].unregistered
  assert providers["other"].unregistered == []

  lifecycle.start(app, ctx)
  assert [r[2:4] for r in providers["other"].registered] == [
    ("photos", "other.example")
  ]


def test_a_route_removed_by_hand_is_warned_about_and_skipped(
  kelso_env, monkeypatch, stub_provider, caplog
):
  provider, app = _started_routes_demo(monkeypatch, kelso_env, stub_provider)
  provider._owners.pop("photos")
  provider._owners["api-photos"] = "someone-else"
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  lifecycle.rm(lifecycle.removal_plan(app, ctx, mode=lifecycle.UNLOAD), ctx)
  assert provider.unregistered == []
  assert "no route found for photos.kelso.localhost" in caplog.text
  assert "belongs to someone-else now" in caplog.text


def test_registering_a_route_names_where_it_points(kelso_env, stub_provider):
  stub_provider()
  kelso_env.set_route_address("192.0.2.10")
  started = kelso_env.run("start", "routes-demo")
  assert started.returncode == 0, started.stderr
  assert "kelso.localhost -> http://192.0.2.10:" in started.stderr


def test_stop_hands_compose_down_every_config_value_empty(kelso_env, monkeypatch):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  compose = (kelso_env.run_root / BASIC / "compose.yml").read_text()
  downs = []
  real = kelso.lib.lifecycle.run.docker_run_command

  def docker(args, **kwargs):
    if args == ["compose", "down"]:
      downs.append(kwargs["env"])
    return real(args, **kwargs)

  monkeypatch.setattr(kelso.lib.lifecycle.run, "docker_run_command", docker)
  assert kelso_env.run("stop", BASIC).returncode == 0

  [env] = downs
  assert env, "basic-features declares config"
  assert set(env.values()) == {""}
  assert all(f"${{{name}}}" in compose for name in env)
  assert compose.count("${__KELSO_CONFIG__") == sum(
    compose.count(f"${{{name}}}") for name in env
  )


# --- bootstrap -------------------------------------------------------------


def run_at(kelso_env, root, *args, **kwargs):
  saved = os.environ["KELSO_ROOT"]
  os.environ["KELSO_ROOT"] = str(root)
  try:
    return kelso_env.run(*args, **kwargs)
  finally:
    os.environ["KELSO_ROOT"] = saved


def test_init_configures_the_default_repos(kelso_env, tmp_path):
  root = tmp_path / "fresh"
  result = run_at(kelso_env, root, "system", "init", input="\n")
  assert result.returncode == 0, result.stderr

  config = load_config_file(root / "config.toml")

  assert set(config.repos) == {"local", "staples"}
  staples = config.repos["staples"]
  assert staples.path == root / "repos" / "staples" and not staples.mirrored
  assert (staples.path / "net.klso.kelso-ui.klso" / "manifest.toml").is_file()
  assert kelso.lib.git.uncommitted(staples.path) == 0
  # The demos are offered, not added: the tutorial at the end adds them.
  assert "kelso repo add github://nepthar/kelso/demo-apps --name demos" in result.stdout
  # local is the hand-drop directory and is never mirrored.
  assert not config.repos["local"].mirrored


def test_system_uninstall_says_how_and_removes_nothing(kelso_env):
  root = kelso_env.config.parent
  result = kelso_env.run("system", "uninstall")
  assert result.returncode == 0, result.stderr
  assert f"sudo rm -rf {root}" in result.stdout
  assert "sudo systemctl disable --now kelsod.service" in result.stdout
  assert kelso_env.config.is_file()


def test_init_offers_the_demos_from_where_kelso_was_installed(
  kelso_env, tmp_path, monkeypatch
):
  monkeypatch.setattr(kelso, "INSTALLED_REF", "v9.9.9")
  root = tmp_path / "fresh"
  result = run_at(kelso_env, root, "system", "init", input="\n")
  assert result.returncode == 0, result.stderr
  assert "github://nepthar/kelso/demo-apps@v9.9.9" in result.stdout


def test_init_schedules_nightly_backups(kelso_env, tmp_path):
  root = tmp_path / "fresh"
  result = run_at(kelso_env, root, "system", "init", input="\n")
  assert result.returncode == 0, result.stderr
  assert load_config_file(root / "config.toml").backup.schedule == "0 3 * * *"


def test_init_refuses_without_git_and_writes_nothing(kelso_env, tmp_path, monkeypatch):
  monkeypatch.setattr(kelso.lib.git, "GIT", "no-such-git")
  root = tmp_path / "fresh"

  result = run_at(kelso_env, root, "system", "init", input="\n")

  assert result.returncode == 1
  assert "git: git is not installed" in result.stderr
  assert not root.exists()


def test_doctor_reports_a_missing_tool(kelso_env, monkeypatch):
  monkeypatch.setattr(kelso.lib.git, "GIT", "no-such-git")
  result = kelso_env.run("doctor")
  assert result.returncode == 1
  assert "git: git is not installed" in result.stdout


def rootless_docker(monkeypatch) -> None:
  real = kelso.lib.doctor.docker_run_command

  def docker(cmd, **kwargs):
    if cmd == ["info"]:
      info = {"SecurityOptions": ["name=seccomp,profile=builtin", "name=rootless"]}
      return DockerReturn(returncode=0, data=[info])
    return real(cmd, **kwargs)

  monkeypatch.setattr(kelso.lib.doctor, "docker_run_command", docker)


def test_init_refuses_rootless_docker(kelso_env, tmp_path, monkeypatch):
  rootless_docker(monkeypatch)
  root = tmp_path / "fresh"

  result = run_at(kelso_env, root, "system", "init", "--yes")

  assert result.returncode == 1
  assert "docker is running rootless" in result.stderr
  assert not root.exists()


def test_doctor_reports_rootless_docker(kelso_env, monkeypatch):
  rootless_docker(monkeypatch)
  result = kelso_env.run("doctor")
  assert result.returncode == 1
  assert "docker is running rootless" in result.stdout


def test_doctor_says_how_to_pick_up_the_docker_group(kelso_env, monkeypatch):
  real = kelso.lib.doctor.docker_run_command

  def docker(cmd, **kwargs):
    if cmd == ["info"]:
      raise DockerError(
        cmd,
        1,
        "permission denied while trying to connect to the Docker daemon socket "
        "at unix:///var/run/docker.sock",
      )
    return real(cmd, **kwargs)

  monkeypatch.setattr(kelso.lib.doctor, "docker_run_command", docker)
  result = kelso_env.run("doctor")
  assert result.returncode == 1
  assert "log out and back in" in result.stdout
  assert "sudo systemctl restart kelsod" in result.stdout


def test_doctor_refuses_a_git_too_old_to_mirror(kelso_env, monkeypatch):
  monkeypatch.setattr(kelso.lib.doctor, "git", lambda *args: "git version 2.20.1")
  result = kelso_env.run("doctor")
  assert result.returncode == 1
  assert "git version 2.20.1 is too old" in result.stdout


def test_init_web_refuses_before_making_anything(kelso_env, tmp_path, monkeypatch):
  monkeypatch.setattr(kelso.cli.system.init.service, "has_systemd", lambda: True)
  root = tmp_path / "fresh"
  result = run_at(kelso_env, root, "system", "init", "--yes", "--web", "--with-phrase")
  assert result.returncode == 1
  assert "--web starts the web UI on a new kelso" in result.stderr
  assert not root.exists()


def test_the_kelsod_table_says_how_this_machines_kelsod_runs(kelso_env):
  written = kelso_env.config.read_text()
  usual = load_config_file(kelso_env.config).kelsod
  assert (usual.port, usual.startup_jobs, usual.startup_run_group) == (
    None,
    "on_startup",
    "late",
  )

  kelso_env.config.write_text(
    written
    + '\n[kelsod]\nport = 9800\nstartup_jobs = "skip"\nstartup_run_group = "always"\n'
  )
  dev = load_config_file(kelso_env.config).kelsod
  assert (dev.port, dev.host, dev.startup_jobs, dev.startup_run_group) == (
    9800,
    "127.0.0.1",
    "skip",
    "always",
  )

  kelso_env.config.write_text(written + '\n[kelsod]\nstartup_jobs = "never"\n')
  with pytest.raises(ValueError, match="kelsod.startup_jobs"):
    load_config_file(kelso_env.config)


def test_kelsod_takes_how_it_runs_from_config_not_flags(monkeypatch, capsys):
  monkeypatch.setattr("sys.argv", ["kelsod", "--port", "9800"])
  with pytest.raises(SystemExit):
    kelso.daemon.server.main()
  assert "unrecognized arguments: --port" in capsys.readouterr().err


def test_kelsod_refuses_to_start_without_docker(kelso_env, monkeypatch, capsys):
  monkeypatch.setattr(
    kelso.daemon.server,
    "tool_problems",
    lambda: [Finding("the docker daemon", "this user cannot reach it")],
  )
  monkeypatch.setattr("sys.argv", ["kelsod"])
  with pytest.raises(SystemExit) as exited:
    kelso.daemon.server.main()
  assert exited.value.code == 1
  assert "kelsod cannot run without these" in capsys.readouterr().err


def test_a_service_that_does_not_stay_up_is_reported(kelso_env, monkeypatch):
  monkeypatch.setattr(kelso.lib.service, "has_systemd", lambda: True)
  monkeypatch.setattr(kelso.lib.service, "write_unit", lambda root: root / "unit")
  monkeypatch.setattr(kelso.lib.service, "activate", lambda: None)
  monkeypatch.setattr(kelso.lib.service, "stays_up", lambda: False)

  result = kelso_env.run("system", "service")

  assert result.returncode == 1
  assert "did not stay running" in result.stderr
  assert "journalctl -u kelsod.service" in result.stderr


def test_init_writes_the_address_it_detects(kelso_env, tmp_path, monkeypatch):
  monkeypatch.setattr(kelso.cli.system.init, "lan_address", lambda: "10.0.0.7")
  monkeypatch.setattr(
    kelso.cli.system.init,
    "adapter_addresses",
    lambda: {"lo": ["127.0.0.1"], "eth0": ["10.0.0.7"]},
  )
  root = tmp_path / "fresh"
  result = run_at(kelso_env, root, "system", "init", "--yes")
  assert result.returncode == 0, result.stderr
  assert str(load_config_file(root / "config.toml").route_address) == "eth0"
  assert "eth0 (10.0.0.7), detected" in result.stdout


def test_init_leaves_the_address_unset_when_it_finds_none(
  kelso_env, tmp_path, monkeypatch
):
  monkeypatch.setattr(kelso.cli.system.init, "lan_address", lambda: None)
  root = tmp_path / "fresh"
  result = run_at(kelso_env, root, "system", "init", "--yes")
  assert result.returncode == 0, result.stderr
  assert not load_config_file(root / "config.toml").route_address
  assert "apps with routes will not start until you set route_address" in result.stdout


def test_init_yes_takes_the_default_root_without_asking(kelso_env, tmp_path):
  root = tmp_path / "fresh"
  # No input at all: a prompt would read EOF and fail.
  result = run_at(kelso_env, root, "system", "init", "--yes")
  assert result.returncode == 0, result.stderr
  assert (root / "config.toml").is_file()
  assert "Kelso root directory" not in result.stdout


def test_the_first_root_found_wins(kelso_env, tmp_path, monkeypatch):
  monkeypatch.delenv("KELSO_ROOT")
  roots = [tmp_path / name for name in ("home", "local", "slash")]
  monkeypatch.setattr(kelso.lib.config, "ROOT_LOCATIONS", roots)
  for root in roots[1:]:
    root.mkdir()
    (root / "config.toml").write_text(kelso_env.config.read_text())

  config = load_config()
  assert config is not None
  assert config.config_path == (roots[1] / "config.toml").resolve()


def test_a_kelso_root_without_a_config_stops_everything(
  kelso_env, tmp_path, monkeypatch
):
  monkeypatch.setenv("KELSO_ROOT", str(tmp_path / "nowhere"))
  # A root the search would otherwise find is not a fallback.
  monkeypatch.setattr(kelso.lib.config, "ROOT_LOCATIONS", [kelso_env.root])

  result = kelso_env.run("ps")

  assert result.returncode == 1
  assert "Error: KELSO_ROOT is set, but no config file exists" in result.stderr
  assert "Run `kelso system init`" in result.stderr
  assert "Traceback" not in result.stderr


def test_init_keeps_a_volume_kind_linked_before_it_ran(kelso_env, tmp_path):
  root = tmp_path / "fresh"
  (root / "volumes").mkdir(parents=True)
  (root / "volumes" / "bulk").symlink_to(tmp_path / "nas-not-mounted")

  result = run_at(kelso_env, root, "system", "init", input="\n")
  assert result.returncode == 0, result.stderr
  assert (root / "volumes" / "bulk").is_symlink()
  assert "-> " + str(tmp_path / "nas-not-mounted") + " (missing)" in result.stdout


def test_init_bootstraps_a_usable_root(kelso_env, tmp_path):
  root = tmp_path / "fresh"
  # init prompts for the root; an empty line accepts KELSO_ROOT as the default.
  result = run_at(kelso_env, root, "system", "init", input="\n")

  assert result.returncode == 0, result.stderr
  assert (root / "config.toml").is_file()
  assert (root / "conf" / "master.key").is_file()
  assert (root / "conf" / "apps").is_dir()
  assert (root / "repos" / "local").is_dir()
  for kind in VOLUME_KINDS:
    assert (root / "volumes" / kind).is_dir(), kind
  for name in VAR_DIRS:
    assert (root / "var" / name).is_dir(), name

  # The master key must be readable back, not merely present: a command against
  # the new root has to load it through load_config_file.
  after = run_at(kelso_env, root, "ps")
  assert after.returncode == 0, after.stderr

  # It comes from a recovery phrase, shown last.
  keyfile = recovery.read_keyfile(root / "conf" / "master.key")
  assert keyfile.seed is not None
  for word in recovery.phrase(keyfile.seed):
    assert word in result.stdout


def test_every_shipped_bundle_loads(kelso_env):
  root = Path(__file__).parents[1]
  shipped = [
    (app_id, apps_dir / rel_path)
    for apps_dir in (root / "apps", root / "demo-apps")
    for app_id, rel_path in scan_bundles(apps_dir)
  ]
  assert shipped, "no bundles found in apps/ or demo-apps/"

  for app_id, source in shipped:
    dest = kelso_env.local_repo / source.name
    if source.is_dir():
      shutil.copytree(source, dest, dirs_exist_ok=True)
    else:
      shutil.copy2(source, dest)
    fresh = KelsoCtx(load_config_file(kelso_env.config))
    app = fresh.resolve_app_id(app_id)
    fresh.app_store(app).set_config("subdomain", False, app.stem)
    lifecycle.load(app, fresh.inventory.bundle(app).path, fresh)
    assert (kelso_env.run_root / app_id / "compose.yml").is_file(), source.name


def test_readme_quickstart_from_repo_apps(kelso_env):
  bundle = Path(__file__).parents[1] / "demo-apps" / "net.klso.demo-routes.klso.md"
  assert bundle.is_file(), bundle

  started = kelso_env.run("start", str(bundle))
  assert started.returncode == 0, started.stderr
  assert "Running net.klso.demo-routes" in started.stdout
  assert "Routes:" in started.stdout

  ps = kelso_env.run("ps")
  assert ps.returncode == 0, ps.stderr
  assert "demo-routes" in ps.stdout


# --- activity log ----------------------------------------------------------


def test_last_action_is_read_in_one_pass(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  assert kelso_env.run("start", "routes-demo").returncode == 0

  ctx = KelsoCtx(load_config_file(kelso_env.config))
  assert {k: v[1] for k, v in read_app_actions(ctx).items()} == {
    "ports-demo": "started",
    "routes-demo": "started",
  }

  listed = kelso_env.run("ps")
  assert listed.returncode == 0, listed.stderr
  assert listed.stdout.count("started") >= 2


def test_removal_is_recorded_when_an_app_is_removed(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0

  ctx = KelsoCtx(load_config_file(kelso_env.config))
  assert read_last_app_action(app_id, ctx) == "started"

  kelso_env.run("stop", app_id)
  assert kelso_env.run("rm", "--purge", app_id, "-y").returncode == 0

  assert not (kelso_env.run_root / app_id).exists()
  assert read_last_app_action(app_id, ctx) == "purged"
  assert f"apps/{app_id}/status" in ctx.activity_log.load()


def _runs(kelso_env) -> list[dict]:
  return activity.list_runs(KelsoCtx(load_config_file(kelso_env.config)))


def test_a_cli_write_is_recorded_as_started_by_the_cli(kelso_env):
  started = kelso_env.start(BASIC, "admin_user=sekrit-name")
  assert started.returncode == 0, started.stderr

  run, configured = _runs(kelso_env)
  assert configured["verb"] == "config"
  assert (run["verb"], run["app_id"], run["status"]) == ("start", BASIC, "ok")
  assert run["started_by"] == "cli"
  # Arguments are not recorded: a config value can be private.
  assert configured["args"] == {} and run["args"] == {}
  log = (kelso_env.root / "var" / "logs" / run["log"]).read_text()
  assert "sekrit-name" not in log


def test_reading_records_nothing(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  before = len(_runs(kelso_env))
  for argv in (["ps"], ["status", "ports-demo"], ["cleanup"], ["cmd", "ports-demo"]):
    assert kelso_env.run(*argv).returncode == 0, argv
  assert len(_runs(kelso_env)) == before


def test_a_failed_cli_write_is_recorded_as_an_error(kelso_env):
  assert kelso_env.run("stop", "ports-demo").returncode == 1
  [run] = _runs(kelso_env)
  assert (run["verb"], run["status"]) == ("stop", "error")


def test_a_cli_write_shows_each_log_line_once(kelso_env):
  assert kelso_env.run("start", "ports-demo").returncode == 0
  assert kelso_env.run("stop", "ports-demo").returncode == 0
  removed = kelso_env.run("rm", "ports-demo", "-y")
  assert removed.returncode == 0, removed.stderr
  assert removed.stderr.count("Removed run directory") == 1
  [run, *_] = _runs(kelso_env)
  log = (kelso_env.root / "var" / "logs" / run["log"]).read_text()
  assert run["verb"] == "rm"
  assert "Removed run directory" in log


# --- running as root -------------------------------------------------------


def test_refuse_root_is_quiet_for_an_ordinary_user(monkeypatch):
  monkeypatch.setattr(os, "geteuid", lambda: 1000)
  assert refuse_root("kelso") is None


def test_refuse_root_names_who_and_what_to_do(monkeypatch):
  monkeypatch.setattr(os, "geteuid", lambda: 0)
  with pytest.raises(RuntimeError) as raised:
    refuse_root("the kelso daemon")
  assert "the kelso daemon" in str(raised.value)
  assert "sudo" in str(raised.value)


def test_every_command_refuses_to_run_as_root(kelso_env, monkeypatch):
  monkeypatch.setattr(os, "geteuid", lambda: 0)
  for argv in (["system", "init"], ["ps"], ["backup", "run", BASIC]):
    refused = kelso_env.run(*argv)
    assert refused.returncode == 1, argv
    assert "refuses to run as root" in refused.stderr, argv


def test_kelsod_refuses_to_run_as_root(monkeypatch, capsys):
  import sys

  from kelso.daemon.server import main as kelsod_main

  monkeypatch.setattr(os, "geteuid", lambda: 0)
  monkeypatch.setattr(sys, "argv", ["kelsod"])
  with pytest.raises(SystemExit) as exit_info:
    kelsod_main()
  assert exit_info.value.code == 1
  assert "kelsod refuses to run as root" in capsys.readouterr().err


# --- activity --------------------------------------------------------------


def _seed_activity(kelso_env, **kwargs):
  from datetime import UTC, datetime, timedelta

  from kelso.lib import activity
  from kelso.lib.apps import AppID

  ctx = KelsoCtx(load_config_file(kelso_env.config))
  started = kwargs.get("started", datetime(2026, 8, 25, 3, 30, tzinfo=UTC))
  app = kwargs.get("app", "ports-demo")
  return activity.record_run(
    ctx,
    kwargs.get("verb", "start"),
    {"app": app or ""},
    app_id=AppID(app) if app else None,
    status=kwargs.get("status", activity.OK),
    started=started,
    finished=started + timedelta(seconds=1),
    output=kwargs.get("output", "up and running"),
    started_by="test",
  )


def test_activity_reports_nothing_when_empty(kelso_env):
  result = kelso_env.run("activity")
  assert result.returncode == 0
  assert "No recorded activity" in result.stdout


def test_activity_lists_recorded_runs(kelso_env):
  _seed_activity(kelso_env, verb="start", app="ports-demo")
  _seed_activity(kelso_env, verb="stop", app="ports-demo", status="error")

  result = kelso_env.run("activity")
  assert result.returncode == 0
  assert "start ports-demo" in result.stdout
  assert "stop ports-demo" in result.stdout
  # Newest first.
  assert result.stdout.index("stop") < result.stdout.index("start")


def test_activity_show_prints_a_run_file(kelso_env):
  _seed_activity(kelso_env, output="the captured output")
  result = kelso_env.run("activity", "--show")
  assert result.returncode == 0
  assert "the captured output" in result.stdout


def test_activity_filters_by_app_stem(kelso_env):
  _seed_activity(kelso_env, app="ports-demo")
  _seed_activity(kelso_env, app="routes-demo")
  result = kelso_env.run("activity", "ports-demo")
  assert "ports-demo" in result.stdout
  assert "routes-demo" not in result.stdout


def test_unload_keeps_data_and_configuration(kelso_env):
  started = kelso_env.start(BASIC, "admin_user=alice")
  assert started.returncode == 0, started.stderr
  data = kelso_env.volumes_root / "data" / BASIC / "config"
  (data / "app.db").write_text("rows")

  removed = kelso_env.run("unload", BASIC, "-y")
  assert removed.returncode == 0, removed.stderr

  # The loaded copy goes...
  assert not (kelso_env.run_root / BASIC).exists()
  # ...and everything that would have to be set up again stays.
  assert (data / "app.db").read_text() == "rows"
  assert "config/admin_user" in kelso_env.app_logtab(BASIC).read_text()


def test_unload_and_rm_keep_an_app_route_allocation(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  allocated = kelso_env.read_db()["routes"][app_id]["web"]["host_port"]

  assert kelso_env.run("unload", app_id, "-y").returncode == 0
  assert kelso_env.read_db()["routes"][app_id]["web"]["host_port"] == allocated

  assert kelso_env.run("load", app_id).returncode == 0
  kelso_env.run("stop", app_id)
  assert kelso_env.run("rm", app_id, "-y").returncode == 0
  assert kelso_env.read_db()["routes"][app_id]["web"]["host_port"] == allocated

  # Only a purge gives the address back.
  kelso_env.run("stop", app_id)
  assert kelso_env.run("rm", "--purge", app_id, "-y").returncode == 0
  assert app_id not in kelso_env.read_db().get("routes", {})


def test_unload_then_load_restores_the_app(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  data = kelso_env.volumes_root / "data" / BASIC / "config"
  (data / "app.db").write_text("rows")
  assert kelso_env.run("unload", BASIC, "-y").returncode == 0

  loaded = kelso_env.run("load", BASIC)
  assert loaded.returncode == 0, loaded.stderr
  assert (kelso_env.run_root / BASIC).is_dir()
  # Reloading did not ask for the config again, and left the data alone.
  assert (data / "app.db").read_text() == "rows"
  assert "config/admin_user" in kelso_env.app_logtab(BASIC).read_text()


def _basic_with_files(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  assert kelso_env.run("stop", BASIC).returncode == 0
  data = kelso_env.volumes_root / "data" / BASIC / "config"
  temp = kelso_env.volumes_root / "temp" / BASIC / "cache"
  (data / "app.db").write_text("rows")
  (temp / "scratch").mkdir()
  (temp / "scratch" / "junk").write_text("junk")
  return data, temp


def _root_scripts(kelso_env) -> list[str]:
  calls = [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]
  return [args[-1] for args in calls if args[0] == "run"]


def test_rm_unloads_and_deletes_temp_keeping_data_and_config(kelso_env):
  data, temp = _basic_with_files(kelso_env)

  removed = kelso_env.run("rm", BASIC, "-y")

  assert removed.returncode == 0, removed.stderr
  assert not (kelso_env.run_root / BASIC).exists()
  assert not (kelso_env.volumes_root / "temp" / BASIC).exists()
  assert (data / "app.db").read_text() == "rows"
  assert "config/admin_user" in kelso_env.app_logtab(BASIC).read_text()
  # Containers write volume files as root, so the host cannot delete them.
  assert "rm -rf" in _root_scripts(kelso_env)[-1]


def test_cleanup_temp_of_one_app_empties_it_and_leaves_it_loaded(kelso_env):
  data, temp = _basic_with_files(kelso_env)

  shown = kelso_env.run("cleanup", BASIC, "--temp")
  assert f"kelso cleanup {BASIC} --temp --apply" in shown.stderr
  assert kelso_env.run("cleanup", BASIC, "--temp", "--apply").returncode == 0

  assert temp.is_dir() and list(temp.iterdir()) == []
  assert (data / "app.db").read_text() == "rows"
  assert (kelso_env.run_root / BASIC).is_dir()
  assert "-mindepth 1 -delete" in _root_scripts(kelso_env)[-1]


def test_rm_reset_deletes_every_volume_and_keeps_the_config(kelso_env):
  data, temp = _basic_with_files(kelso_env)

  reset = kelso_env.run("rm", "--reset", BASIC, "-y")
  assert reset.returncode == 0, reset.stderr
  assert f"`kelso start {BASIC}` starts it afresh" in reset.stdout

  assert not (kelso_env.run_root / BASIC).exists()
  assert not data.exists() and not temp.exists()
  assert "config/admin_user" in kelso_env.app_logtab(BASIC).read_text()
  started = kelso_env.run("start", BASIC)
  assert started.returncode == 0, started.stderr
  assert data.is_dir() and list(data.iterdir()) == []


def test_rm_refuses_a_running_app_and_unload_does_not(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  for argv in (["rm"], ["rm", "--reset"], ["rm", "--purge"]):
    refused = kelso_env.run(*argv, BASIC, "-y")
    assert refused.returncode == 1, argv
    assert f"kelso stop {BASIC}" in refused.stderr
  assert kelso_env.run("unload", BASIC, "-y").returncode == 0


def test_rm_then_start_starts_afresh_with_the_same_config(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  kelso_env.run("stop", BASIC)
  assert kelso_env.run("rm", BASIC, "-y").returncode == 0

  started = kelso_env.run("start", BASIC)
  assert started.returncode == 0, started.stderr
  assert (kelso_env.volumes_root / "data" / BASIC / "config").is_dir()


def test_each_removal_records_what_it_did(kelso_env):
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  for argv, action in (
    (["unload", BASIC, "-y"], "unloaded"),
    (["cleanup", BASIC, "--temp", "--apply"], "cleared-temp"),
    (["rm", "--reset", BASIC, "-y"], "reset"),
    (["rm", BASIC, "-y"], "removed"),
    (["rm", "--purge", BASIC, "-y"], "purged"),
  ):
    assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
    assert kelso_env.run("stop", BASIC).returncode == 0
    (kelso_env.volumes_root / "temp" / BASIC / "cache" / "junk").write_text("x")
    assert kelso_env.run(*argv).returncode == 0, argv
    assert read_last_app_action(BASIC, ctx) == action


def test_unload_confirmation_says_what_it_keeps(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0

  declined = kelso_env.run("unload", BASIC, input="n\n", tty=True)
  assert declined.returncode == 0, declined.stderr
  assert "Configuration and volume data will be kept" in declined.stdout
  assert f"kelso rm {BASIC}" in declined.stdout
  # Nothing irreversible is at stake, so it must not borrow rm's warning.
  assert "back it up first" not in declined.stdout
  # Where kelso keeps a loaded copy is not the operator's problem.
  assert str(kelso_env.run_root) not in declined.stdout
  assert "Nothing removed" in declined.stdout
  assert (kelso_env.run_root / BASIC).is_dir()


def test_a_dropped_config_key_says_what_to_do_with_it(kelso_env):
  text = kelso_env.config.read_text()
  kelso_env.config.write_text('kelso_address = "10.0.0.5"\nbogus = 1\n' + text)

  refused = kelso_env.run("ps")

  assert refused.returncode == 1
  assert "kelso_address: renamed; change it to route_address" in refused.stderr
  assert "bogus: not a setting; check its spelling or delete it" in refused.stderr


def test_unload_of_an_app_no_repo_carries_does_not_suggest_loading_by_id(kelso_env):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  source = ctx.inventory.bundle(ctx.resolve_app_id("ports-demo")).path
  moved = source.with_name("elsewhere" + "".join(source.suffixes))
  source.rename(moved)

  done = kelso_env.run("unload", "ports-demo", "-y")

  assert done.returncode == 0, done.stderr
  assert "No repo has" in done.stdout
  assert "Load it again with" not in done.stdout


def test_config_edit_without_a_terminal_refuses_and_names_set(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  refused = kelso_env.run("config", BASIC, "--edit")
  assert refused.returncode == 2
  assert f"kelso config {BASIC} NAME=VALUE" in refused.stderr


def test_unload_without_a_terminal_refuses_and_names_the_flag(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0

  refused = kelso_env.run("unload", BASIC)
  assert refused.returncode == 2
  assert "--yes" in refused.stderr
  assert (kelso_env.run_root / BASIC).is_dir()


def test_ps_reports_what_an_unloaded_app_kept(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  assert kelso_env.run("unload", BASIC, "-y").returncode == 0
  assert BASIC not in kelso_env.run("ps").stdout

  listed = kelso_env.run("ps", "-a")
  assert listed.returncode == 0, listed.stderr
  row = _ps_row(listed.stdout, BASIC)
  # STATUS says where it stands, and CONFIG/VOLUMES say what survived --
  # read from the bundle, since there is no loaded manifest any more.
  assert row[1] == "unloaded"
  assert row[2] == "ready"
  assert row[3:5] == ["3", "kept"]


def test_ps_forgets_an_app_once_it_is_purged(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  kelso_env.run("stop", BASIC)
  assert kelso_env.run("rm", "--purge", BASIC, "-y").returncode == 0
  assert BASIC not in kelso_env.run("ps").stdout


def test_rm_purge_takes_everything_but_backups(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  assert kelso_env.run("backup", "run", BASIC).returncode == 0
  kelso_env.run("stop", BASIC)
  purged = kelso_env.run("rm", "--purge", BASIC, "-y")
  assert purged.returncode == 0, purged.stderr

  assert not (kelso_env.run_root / BASIC).exists()
  assert not kelso_env.app_logtab(BASIC).exists()
  assert not (kelso_env.volumes_root / "data" / BASIC).exists()
  listed = kelso_env.run("backup", "list", BASIC)
  assert BASIC in listed.stdout


def test_unload_says_how_to_load_it_again(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  done = kelso_env.run("unload", BASIC, "-y")
  assert "Configuration and volume data were kept" in done.stdout
  assert f"kelso load {BASIC}" in done.stdout


def test_status_app_falls_back_to_the_bundle_when_unloaded(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  assert kelso_env.run("unload", BASIC, "-y").returncode == 0

  inspected = kelso_env.run("status", BASIC)
  assert inspected.returncode == 0, inspected.stderr
  # Not an errno about a missing manifest.
  assert "No such file" not in inspected.stderr
  assert "not loaded; `kelso start` loads it from" in inspected.stdout


def test_system_volumes_says_which_volume_is_orphaned(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  (kelso_env.volumes_root / "data" / BASIC / "retired").mkdir()

  listed = kelso_env.run("system", "volumes")
  assert listed.returncode == 0, listed.stderr
  uses = {line.split()[1]: line.split()[3] for line in listed.stdout.splitlines()[2:]}
  assert uses == {"config": "idle", "cache": "idle", "retired": "orphaned"}


def test_status_app_says_each_volumes_kind_and_when_nothing_runs(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0

  inspected = kelso_env.run("status", BASIC, "--all")
  assert inspected.returncode == 0, inspected.stderr
  assert "State:       not running" in inspected.stdout
  assert "bin (app, read-only): $app/bin" in inspected.stdout
  assert f"config (data): {kelso_env.volumes_root / 'data' / BASIC / 'config'}" in (
    inspected.stdout
  )


def test_status_shows_each_section(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=root").returncode == 0

  shown = kelso_env.run("status")
  assert shown.returncode == 0, shown.stderr
  sections = [block.splitlines()[0] for block in shown.stdout.split("\n\n")]
  assert sections[1:] == [
    "Apps",
    "Routes",
    "Locations",
    "Volumes",
    "Backups    none yet; `kelso backup run` takes one",
    "Doctor     0 problems, 0 warnings",
  ]
  apps = shown.stdout.split("\n\n")[1]
  assert any(line.split()[:3] == [BASIC, "ok", "1/1"] for line in apps.splitlines())
  volumes = shown.stdout.split("\n\n")[4]
  assert volumes.splitlines()[1].split() == ["KIND", "DEVICE", "SIZE", "FREE"]
  rows = [line.split() for line in volumes.splitlines()[3:7]]
  assert [row[0] for row in rows] == ["bulk", "data", "logs", "temp"]
  # BASIC's data volume has no reading: kelsod is not running in tests.
  assert rows[1][1] != "-" and rows[1][2] == "-"
  assert volumes.splitlines()[-1].startswith("No sizes: kelsod is not recording")


def test_status_says_where_each_location_links(kelso_env, tmp_path):
  nas = tmp_path / "nas-bulk"
  nas.mkdir()
  kelso_env.volumes_root.mkdir(exist_ok=True)
  (kelso_env.volumes_root / "bulk").symlink_to(nas)
  (kelso_env.volumes_root / "data").mkdir()
  (kelso_env.root / "backups").symlink_to(tmp_path / "unmounted")
  (kelso_env.root / "external-data").mkdir()

  shown = kelso_env.run("status")
  assert shown.returncode == 0, shown.stderr
  locations = shown.stdout.split("\n\n")[3].splitlines()
  assert locations[1].split() == ["FOLDER", "PATH"]
  where = {line.split()[0]: " ".join(line.split()[1:]) for line in locations[3:]}
  assert where["$kelso"] == str(kelso_env.root)
  assert where["volumes/bulk"] == f"→ {nas}"
  assert where["volumes/data"] == "$kelso/volumes/data"
  assert where["volumes/logs"] == "$kelso/volumes/logs (not created yet)"
  assert where["backups"] == f"→ {tmp_path / 'unmounted'} (missing)"
  assert where["media"] == "(host) $kelso/external-data"
  assert where["other"] == "(host) $kelso/other-data (missing)"


TAGS = {"v1.0.1": "a" * 40, "v1.0.2": "b" * 40, "latest": "b" * 40}


@pytest.fixture
def installed(monkeypatch):
  monkeypatch.setattr(kelso, "INSTALLED_FROM", "https://github.com/nepthar/kelso")
  monkeypatch.setattr(kelso, "INSTALLED_REF", "v1.0.1")
  monkeypatch.setattr(kelso, "INSTALLED_COMMIT", "a" * 40)
  monkeypatch.setattr(kelso, "RELEASE", "1.0.1")
  monkeypatch.setattr(kelso.lib.git, "remote_tags", lambda url: dict(TAGS))
  monkeypatch.setattr("shutil.which", lambda name: f"/bin/{name}")


def test_system_update_refuses_a_kelso_that_follows_nothing(kelso_env, monkeypatch):
  monkeypatch.setattr(kelso, "INSTALLED_FROM", None)
  result = kelso_env.run("system", "update")
  assert result.returncode == 1
  assert "nothing for it to follow" in result.stderr


def test_system_update_offers_the_release_latest_names(kelso_env, installed):
  result = kelso_env.run("system", "update")
  assert result.returncode == 2
  assert "to v1.0.2 (bbbbbbb)" in result.stderr
  assert "--human-yes" in result.stderr


def test_system_update_stops_at_the_newest_release(kelso_env, installed, monkeypatch):
  monkeypatch.setattr(kelso, "INSTALLED_REF", "latest")
  monkeypatch.setattr(kelso, "INSTALLED_COMMIT", "b" * 40)
  result = kelso_env.run("system", "update")
  assert result.returncode == 0, result.stderr
  assert "is the newest" in result.stdout


def test_system_update_needs_latest_to_name_a_release(
  kelso_env, installed, monkeypatch
):
  monkeypatch.setattr(kelso.lib.git, "remote_tags", lambda url: {"latest": "c" * 40})
  result = kelso_env.run("system", "update")
  assert result.returncode == 1
  assert "no `latest` tag that names a release" in result.stderr


def _staples(kelso_env, monkeypatch) -> Path:
  monkeypatch.setattr(kelso.lib.service, "has_systemd", lambda: False)
  with kelso_env.config.open("a") as config:
    config.write('\n[repo.staples]\npath = "repos/staples"\n')
  return kelso_env.config.parent / "repos" / "staples"


def test_system_update_post_replaces_staples_with_this_kelsos_apps(
  kelso_env, monkeypatch
):
  folder = _staples(kelso_env, monkeypatch)
  assert kelso_env.run("system", "update", "--post").returncode == 0
  manifest = folder / "net.klso.kelso-ui.klso" / "manifest.toml"
  manifest.unlink()
  assert kelso.lib.git.commit_all(folder, "kelso 0.0.1")

  result = kelso_env.run("system", "update", "--post")

  assert result.returncode == 0, result.stderr
  assert manifest.is_file()
  assert f"Copied its apps to {folder}" in result.stdout


def test_system_update_post_leaves_a_staples_someone_changed(kelso_env, monkeypatch):
  folder = _staples(kelso_env, monkeypatch)
  assert kelso_env.run("system", "update", "--post").returncode == 0
  (folder / "mine.txt").write_text("keep me")

  result = kelso_env.run("system", "update", "--post")

  assert result.returncode == 1
  assert "has changes kelso did not make" in result.stderr
  assert (folder / "mine.txt").read_text() == "keep me"


def test_system_update_never_offers_an_older_release(kelso_env, installed, monkeypatch):
  monkeypatch.setattr(kelso, "INSTALLED_REF", "latest")
  monkeypatch.setattr(kelso, "RELEASE", "1.0.3")
  monkeypatch.setattr(kelso, "INSTALLED_COMMIT", "c" * 40)
  result = kelso_env.run("system", "update")
  assert result.returncode == 0, result.stderr
  assert "is the newest" in result.stdout


def test_remote_sha_names_the_branch_asked_for_and_peels_a_tag(tmp_path):
  git = kelso.lib.git.git
  git("init", "-q", "-b", "main", str(tmp_path))
  commit = [
    "-c",
    "user.name=t",
    "-c",
    "user.email=t@t",
    "commit",
    "-q",
    "--allow-empty",
  ]
  git(*commit, "-m", "one", cwd=tmp_path)
  main = git("rev-parse", "HEAD", cwd=tmp_path)
  git(
    "-c",
    "user.name=t",
    "-c",
    "user.email=t@t",
    "tag",
    "-a",
    "v1.0.0",
    "-m",
    "x",
    cwd=tmp_path,
  )
  git("checkout", "-q", "-b", "a/main", cwd=tmp_path)
  git(*commit, "-m", "two", cwd=tmp_path)

  assert kelso.lib.git.remote_sha(str(tmp_path), "main") == main
  assert kelso.lib.git.remote_sha(str(tmp_path), "v1.0.0") == main
  assert kelso.lib.git.remote_tags(str(tmp_path)) == {"v1.0.0": main}
  assert kelso.lib.git.remote_sha(str(tmp_path), "gone") is None


def test_a_staples_copy_cut_short_is_finished_by_the_next(kelso_env, monkeypatch):
  folder = _staples(kelso_env, monkeypatch)
  assert kelso_env.run("system", "update", "--post").returncode == 0
  (folder / "README.md").unlink()
  (folder / ".git" / "kelso-replacing").touch()

  result = kelso_env.run("system", "update", "--post")

  assert result.returncode == 0, result.stderr
  assert (folder / "README.md").is_file()
  assert not (folder / ".git" / "kelso-replacing").exists()
  assert kelso.lib.git.uncommitted(folder) == 0


def test_init_web_refuses_a_machine_with_no_lan_address(
  kelso_env, tmp_path, monkeypatch
):
  monkeypatch.setattr(kelso.cli.system.init.service, "has_systemd", lambda: True)
  monkeypatch.setattr(kelso.cli.system.init, "lan_address", lambda: None)
  root = tmp_path / "fresh"
  result = run_at(kelso_env, root, "system", "init", "--yes", "--web")
  assert result.returncode == 1
  assert "could not find this machine's LAN address" in result.stderr
  assert not root.exists()


def test_init_human_yes_is_only_for_the_web_ui(kelso_env, tmp_path):
  root = tmp_path / "fresh"
  result = run_at(kelso_env, root, "system", "init", "--yes", "--human-yes")
  assert result.returncode == 1
  assert "--human-yes answers for the web UI" in result.stderr
  assert not root.exists()
