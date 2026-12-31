import json
import os
import re
import shutil
from datetime import datetime, timedelta

import pytest
import yaml

from kelso.lib import backup as backup_lib
from kelso.lib.apps import AppID, read_app_status
from kelso.lib.backup import Backup, BackupKeep, BackupRun, expired, next_backup_at
from kelso.lib.config import load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.lib.restic import RESTIC_IMAGE
from kelso.lib.rootfs import ROOTFS_IMAGE, run_as_root
from kelso.lib.store import ROUTES_UNPUBLISHED
from kelso.lib.views import app_view, backups_view
from kelso.operations import backup as backup_ops
from kelso.operations.restore import restore, restore_plan

BASIC = "net.klso.basic-features"


def _write_bundle(kelso_env, name: str, manifest: str):
  bundle = kelso_env.local_repo / f"{name}.klso"
  bundle.mkdir(exist_ok=True)
  path = bundle / "manifest.toml"
  path.write_text(manifest)
  return path


def _ctx(kelso_env) -> KelsoCtx:
  return KelsoCtx(load_config_file(kelso_env.config))


def _backups(kelso_env, app: str | None = None) -> list[Backup]:
  ctx = _ctx(kelso_env)
  return backup_lib.backups(backup_lib.repository(ctx), app)


def _back_up(kelso_env, app: str) -> str:
  taken = kelso_env.run("backup", "run", app)
  assert taken.returncode == 0, taken.stderr
  return taken.stdout.split("Backup ")[1].split()[0]


def _runs(kelso_env, image: str) -> list[list[str]]:
  return [
    entry["args"]
    for entry in map(json.loads, kelso_env.docker_log.read_text().splitlines())
    if entry["args"][0] == "run" and image in entry["args"]
  ]


def _mounts(args: list[str]) -> list[str]:
  return [args[i + 1] for i, arg in enumerate(args) if arg == "-v"]


def _ps_row(kelso_env, app: str) -> list[str]:
  out = kelso_env.run("ps").stdout
  return next(line for line in out.splitlines() if line.startswith(app)).split()


def test_a_backup_holds_data_config_and_bundle_at_fixed_paths(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  volume = kelso_env.volumes_root / "data" / BASIC / "config"
  (volume / "db.txt").write_text("v1")
  _back_up(kelso_env, BASIC)

  backup = next(args for args in _runs(kelso_env, RESTIC_IMAGE) if "backup" in args)
  base = f"/kelso/app/{BASIC}"
  mounts = _mounts(backup)
  assert f"{volume.resolve()}:{base}/data/config:ro" in mounts
  bundle = kelso_env.run_root / BASIC / "app_bundle"
  assert f"{bundle.resolve()}:{base}/app_bundle:ro" in mounts
  assert "-e" in backup and "RESTIC_PASSWORD" in backup
  assert not any(arg.startswith("RESTIC_PASSWORD=") for arg in backup)

  [taken] = _backups(kelso_env, BASIC)
  assert taken.reason == "manual"
  assert taken.kelso_id == _ctx(kelso_env).kelso_id()
  assert len(taken.kelso_id) == 16


def test_the_first_backup_says_the_phrase_is_the_only_way_in(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  first = kelso_env.run("backup", "run")
  assert first.returncode == 0, first.stderr
  assert "kelso secret recovery-phrase" in first.stdout
  assert "Backed up kelso's own state" in first.stdout

  second = kelso_env.run("backup", "run")
  assert "kelso secret recovery-phrase" not in second.stdout


def test_a_running_app_is_stopped_for_its_backup_and_started_again(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  _back_up(kelso_env, app_id)
  assert _ps_row(kelso_env, app_id)[1] == "running"

  calls = [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]
  backed_up = next(
    i
    for i, args in enumerate(calls)
    if RESTIC_IMAGE in args and "backup" in args and "--dry-run" not in args
  )
  compose = [args[:2] for args in calls if args[0] == "compose"]
  before = [args[:2] for args in calls[:backed_up] if args[0] == "compose"]
  after = [args[:2] for args in calls[backed_up:] if args[0] == "compose"]
  assert before[-1] in (["compose", "down"], ["compose", "stop"])
  assert after[0] == ["compose", "up"]
  assert compose


def test_an_unloaded_app_with_kept_data_is_backed_up(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  (kelso_env.volumes_root / "data" / BASIC / "config" / "db.txt").write_text("kept")
  assert kelso_env.run("unload", BASIC, "-y").returncode == 0

  assert kelso_env.run("backup", "run").returncode == 0
  [backup] = _backups(kelso_env, BASIC)
  assert "data" in backup.snapshots


def test_backup_keeps_folders_dropped_from_the_manifest(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  ctx = _ctx(kelso_env)
  data = kelso_env.volumes_root / "data" / BASIC / "old"
  bulk = kelso_env.volumes_root / "bulk" / BASIC / "old"
  data.mkdir()
  bulk.mkdir(parents=True)
  with ctx.app_lock(BASIC, "test") as store:
    store.set_backup_bulk("old", True)
  assert data in backup_lib.app_sources(ctx, BASIC)
  assert bulk in backup_lib.bulk_sources(ctx, BASIC)


def test_an_empty_data_folder_for_an_unknown_app_is_not_backed_up(kelso_env):
  (kelso_env.volumes_root / "data" / "gone").mkdir(parents=True)
  assert "gone" not in backup_lib.backed_up_apps(_ctx(kelso_env))


def test_a_backup_knows_its_size_and_can_be_deleted(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  (kelso_env.volumes_root / "data" / BASIC / "config" / "db.txt").write_text("x" * 5000)
  run = _back_up(kelso_env, BASIC)
  [backup] = _backups(kelso_env, BASIC)
  assert backup.size >= 5000

  deleted = kelso_env.run("backup", "delete", BASIC, run)
  assert deleted.returncode == 0, deleted.stderr
  assert _backups(kelso_env, BASIC) == []
  assert any("prune" in args for args in _runs(kelso_env, RESTIC_IMAGE))


BULK_APP = """\
[app]
version = "1.0.0"
network_mode = "open"

[volumes]
db     = { kind = "data" }
movies = { kind = "bulk" }
logs = { kind = "logs" }

[run.main]
image   = "alpine:latest"
volumes = { db = "/db", movies = "/movies", logs = "/logs" }
"""


def test_bulk_volumes_are_only_backed_up_when_turned_on(kelso_env):
  _write_bundle(kelso_env, "bulk-demo", BULK_APP)
  assert kelso_env.run("load", "bulk-demo").returncode == 0
  movie = kelso_env.volumes_root / "bulk" / "bulk-demo" / "movies" / "film.mkv"
  movie.write_text("frames")

  _back_up(kelso_env, "bulk-demo")
  [first] = _backups(kelso_env, "bulk-demo")
  assert set(first.snapshots) == {"data"}

  listed = kelso_env.run("config", "bulk-demo")
  assert "movies" in listed.stdout and "off" in listed.stdout
  assert kelso_env.run("start", "bulk-demo").returncode == 0
  turned = kelso_env.run("config", "bulk-demo", "backup.movies=on")
  assert turned.returncode == 0, turned.stderr
  assert "kelso restart" not in turned.stderr
  assert _ps_row(kelso_env, "bulk-demo")[2] == "ready"

  backup_id = _back_up(kelso_env, "bulk-demo")
  second = next(b for b in _backups(kelso_env, "bulk-demo") if b.id == backup_id)
  assert set(second.snapshots) == {"data", "bulk"}

  assert kelso_env.run("stop", "bulk-demo").returncode == 0
  movie.write_text("re-encoded")
  restored = kelso_env.run("restore", "bulk-demo", backup_id, "-y")
  assert restored.returncode == 0, restored.stderr
  assert movie.read_text() == "frames"


def test_only_bulk_volumes_can_be_toggled(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  refused = kelso_env.run("config", BASIC, "backup.config=off")
  assert refused.returncode == 2
  assert "Only bulk volumes" in refused.stderr

  missing = kelso_env.run("config", BASIC, "backup.nope=on")
  assert missing.returncode == 2
  assert "no config named 'backup.nope'" in missing.stderr


def test_a_dangling_backups_link_is_refused(kelso_env, tmp_path):
  backups = kelso_env.root / "backups"
  if backups.exists():
    backups.rmdir()
  backups.symlink_to(tmp_path / "nas" / "kelso")
  assert kelso_env.run("load", BASIC).returncode == 0

  refused = kelso_env.run("backup", "run")
  assert refused.returncode == 1
  assert "not there" in refused.stderr
  assert backups.is_symlink()


def test_a_linked_destination_holds_the_repository(kelso_env, tmp_path):
  elsewhere = tmp_path / "nas" / "kelso"
  elsewhere.mkdir(parents=True)
  backups = kelso_env.root / "backups"
  if backups.exists():
    backups.rmdir()
  backups.symlink_to(elsewhere)
  assert kelso_env.run("load", BASIC).returncode == 0
  _back_up(kelso_env, BASIC)
  assert (elsewhere / "config").is_file()


def test_require_mount_refuses_a_destination_on_the_kelso_disk(kelso_env):
  config = kelso_env.config
  config.write_text(config.read_text() + "\n[backup]\nrequire_mount = true\n")
  assert kelso_env.run("load", BASIC).returncode == 0
  refused = kelso_env.run("backup", "run")
  assert refused.returncode == 1
  assert "require_mount" in refused.stderr


def test_a_bad_schedule_is_a_config_error(kelso_env):
  config = kelso_env.config
  config.write_text(config.read_text() + '\n[backup]\nschedule = "every night"\n')
  result = kelso_env.run("ps")
  assert result.returncode == 1
  assert "[backup] schedule" in result.stderr


def test_restore_brings_a_data_volume_back(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  volume = kelso_env.volumes_root / "data" / BASIC / "config"
  (volume / "db.txt").write_text("v1")
  (volume / "current").symlink_to("db.txt")
  backup_id = _back_up(kelso_env, BASIC)

  (volume / "db.txt").write_text("v2")
  (volume / "stray.txt").write_text("written since")

  restored = kelso_env.run("restore", BASIC, backup_id, "-y")
  assert restored.returncode == 0, restored.stderr
  assert (volume / "db.txt").read_text() == "v1"
  assert not (volume / "stray.txt").exists()
  assert os.readlink(volume / "current") == "db.txt"

  # One container removes the live volume and copies the backup's in, so a
  # container that cannot start has deleted nothing.
  put_back = next(
    args for args in _runs(kelso_env, ROOTFS_IMAGE) if args[-1].startswith("set -e;")
  )
  data_root = (kelso_env.volumes_root / "data" / BASIC).resolve()
  assert put_back[-1].startswith(f"set -e; rm -rf -- {data_root / 'config'}; cp -a -- ")
  assert not (kelso_env.root / "var" / "temp" / "restore" / BASIC).exists()


def test_restore_rebuilds_a_removed_app(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  backup_id = _back_up(kelso_env, app_id)

  kelso_env.run("stop", app_id)
  assert kelso_env.run("rm", app_id, "-y").returncode == 0
  assert not (kelso_env.run_root / app_id).exists()

  restored = kelso_env.run("restore", app_id, backup_id, "-y")
  assert restored.returncode == 0, restored.stderr
  assert kelso_env.app_logtab(app_id).is_file()

  compose = yaml.safe_load((kelso_env.run_root / app_id / "compose.yml").read_text())
  assert compose["services"]["main"]["ports"] == [
    "127.0.0.1:41000:8080",
    "127.0.0.1:9000:80",
  ]
  assert read_app_status(app_id, _ctx(kelso_env)) == "restored"
  assert kelso_env.run("start", app_id).returncode == 0


def test_restore_replaces_config_and_backs_up_what_was_there(kelso_env):
  app_id = "routes-demo"
  assert kelso_env.start(app_id, "subdomain=photos").returncode == 0
  backup_id = _back_up(kelso_env, app_id)
  assert kelso_env.run("stop", app_id).returncode == 0
  assert kelso_env.run("config", app_id, "subdomain=albums").returncode == 0

  restored = kelso_env.run("restore", app_id, backup_id, "-y")
  assert restored.returncode == 0, restored.stderr
  shown = kelso_env.run("config", app_id, "subdomain")
  assert shown.stdout.strip() == "photos"
  assert [b.reason for b in _backups(kelso_env, app_id)] == ["manual", "pre-restore"]


def test_restore_no_backup_takes_none_first(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("load", app_id).returncode == 0
  with _ctx(kelso_env).app_lock(app_id, "test") as store:
    store.set_meta(ROUTES_UNPUBLISHED, "old failure")
  backup_id = _back_up(kelso_env, app_id)
  restored = kelso_env.run("restore", app_id, backup_id, "-y", "--no-backup")
  assert _ctx(kelso_env).app_store(app_id).get_meta(ROUTES_UNPUBLISHED) is None
  assert restored.returncode == 0, restored.stderr
  assert [b.reason for b in _backups(kelso_env, app_id)] == ["manual"]


def test_undoing_the_last_restore_takes_no_new_pre_restore_backup(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("load", app_id).returncode == 0
  backup_id = _back_up(kelso_env, app_id)
  assert kelso_env.run("restore", app_id, backup_id, "-y").returncode == 0
  [pre] = [b for b in _backups(kelso_env, app_id) if b.reason == "pre-restore"]

  undo = kelso_env.run("restore", app_id, pre.id, "-y")
  assert undo.returncode == 0, undo.stderr
  assert [b.id for b in _backups(kelso_env, app_id) if b.reason == "pre-restore"] == [
    pre.id
  ]


def test_restore_refuses_while_containers_are_running(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  backup_id = _back_up(kelso_env, app_id)
  refused = kelso_env.run("restore", app_id, backup_id, "-y")
  assert refused.returncode == 1
  assert f"kelso stop {app_id}" in refused.stderr


def test_restore_names_the_backups_it_could_have_used(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("load", app_id).returncode == 0
  backup_id = _back_up(kelso_env, app_id)
  missing = kelso_env.run("restore", app_id, "19990101-000000", "-y")
  assert missing.returncode == 1
  assert backup_id in missing.stderr


def test_restore_declined_at_the_prompt_changes_nothing(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("load", app_id).returncode == 0
  backup_id = _back_up(kelso_env, app_id)
  marker = kelso_env.run_root / app_id / "app_bundle" / "marker.txt"
  marker.write_text("still here")
  declined = kelso_env.run("restore", app_id, backup_id, input="n\n", tty=True)
  assert declined.returncode == 0, declined.stderr
  assert "Nothing restored." in declined.stdout
  assert marker.exists()


def test_backup_list_shows_newest_first(kelso_env):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("backup", "run").returncode == 0
  assert kelso_env.run("backup", "run", "ports-demo").returncode == 0
  listed = kelso_env.run("backup", "list")
  assert listed.returncode == 0, listed.stderr
  rows = [line.split() for line in listed.stdout.splitlines()[2:]]
  assert [row[1] for row in rows] == ["ports-demo", "ports-demo", BASIC]
  assert rows[0][0] > rows[1][0]


def test_update_without_a_backup_disk_changes_nothing_unless_told(kelso_env, tmp_path):
  assert kelso_env.run("load", BASIC).returncode == 0
  backups = kelso_env.root / "backups"
  if backups.exists():
    backups.rmdir()
  backups.symlink_to(tmp_path / "gone")
  refused = kelso_env.run("update", BASIC)
  assert refused.returncode == 1
  assert "--no-backup" in refused.stderr


def test_a_backup_without_room_for_it_is_refused(kelso_env, monkeypatch):
  assert kelso_env.run("load", BASIC).returncode == 0
  (kelso_env.volumes_root / "data" / BASIC / "config" / "db.txt").write_text("x" * 5000)
  monkeypatch.setattr(backup_lib, "free_bytes", lambda _path: 100)
  refused = kelso_env.run("backup", "run", BASIC)
  assert refused.returncode == 1
  assert "Not enough space" in refused.stderr
  assert _backups(kelso_env, BASIC) == []


def test_backup_run_reports_when_the_repository_fails_its_check(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  _back_up(kelso_env, BASIC)
  (kelso_env.root / "backups" / "corrupt").touch()
  checked = kelso_env.run("backup", "run", BASIC)
  assert checked.returncode == 1
  assert checked.stderr.count("repository contains errors") == 1


def test_update_skips_full_repository_check(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  _back_up(kelso_env, BASIC)
  before = len(_runs(kelso_env, RESTIC_IMAGE))
  assert kelso_env.run("update", BASIC).returncode == 0
  update_runs = _runs(kelso_env, RESTIC_IMAGE)[before:]
  assert not any("check" in args for args in update_runs)


def test_a_stale_lock_is_cleared_and_the_update_goes_ahead(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  _back_up(kelso_env, BASIC)
  lock = kelso_env.root / "backups" / "lock"
  lock.write_text("stale")
  assert kelso_env.run("update", BASIC).returncode == 0
  assert not lock.exists()


def test_update_replaces_a_loaded_manifest_that_no_longer_parses(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  (kelso_env.run_root / BASIC / "app_bundle" / "manifest.toml").write_text("x = [")
  updated = kelso_env.run("update", BASIC)
  assert updated.returncode == 0, updated.stderr
  assert "broken manifest" not in kelso_env.run("ps").stdout


def test_a_held_lock_still_refuses_the_update(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  _back_up(kelso_env, BASIC)
  (kelso_env.root / "backups" / "lock").write_text("held")
  refused = kelso_env.run("update", BASIC)
  assert refused.returncode == 1
  assert "Nothing changed" in refused.stderr
  assert "already locked" in refused.stderr


def _b(name: str, reason: str, time: str) -> BackupRun:
  run = time.replace("-", "").replace(":", "").replace("T", "-").rstrip("Z")
  return BackupRun(run, time, reason, {"data": name})


def _names(found: list[BackupRun]) -> set[str]:
  return {b.snapshots["data"] for b in found}


def _days_ago(n: int, hour: int = 3) -> str:
  moment = datetime(2026, 10, 31, hour) - timedelta(days=n)
  return moment.isoformat() + "Z"


def test_scheduled_backups_thin_out_by_day_week_and_month():
  scheduled = [_b(f"s{n}", "scheduled", _days_ago(n)) for n in range(60)]
  gone = {b.snapshots["data"] for b in expired(scheduled, BackupKeep())}
  kept = sorted(
    {b.snapshots["data"] for b in scheduled} - gone, key=lambda r: int(r[1:])
  )
  # 3 daily: today and the two days before. 2 weekly: the newest of this week
  # and of last week. 1 monthly: the newest of this month.
  this_week_newest = "s0"
  last_week_newest = next(
    f"s{n}"
    for n in range(60)
    if datetime.fromisoformat(_days_ago(n)).isocalendar().week
    == datetime.fromisoformat(_days_ago(0)).isocalendar().week - 1
  )
  assert kept == sorted(
    {"s0", "s1", "s2", this_week_newest, last_week_newest}, key=lambda r: int(r[1:])
  )


def test_manual_backups_keep_the_newest_five():
  manual = [_b(f"m{n}", "manual", _days_ago(n)) for n in range(8)]
  kept = _names(manual) - _names(expired(manual, BackupKeep()))
  assert kept == {"m0", "m1", "m2", "m3", "m4"}


def test_update_and_pre_restore_backups_never_push_out_manual_ones():
  found = [
    *(_b(f"m{n}", "manual", _days_ago(n + 10)) for n in range(5)),
    *(_b(f"u{n}", "update", _days_ago(n)) for n in range(3)),
    *(_b(f"p{n}", "pre-restore", _days_ago(n)) for n in range(3)),
  ]
  kept = _names(found) - _names(expired(found, BackupKeep()))
  assert kept == {"m0", "m1", "m2", "m3", "m4", "u0", "p0"}


def test_a_run_forgets_what_the_policy_no_longer_wants(kelso_env):
  config = kelso_env.config
  config.write_text(config.read_text() + "\n[backup]\nkeep = { manual = 2 }\n")
  assert kelso_env.run("load", "ports-demo").returncode == 0
  taken = [_back_up(kelso_env, "ports-demo") for _ in range(3)]
  assert [b.id for b in _backups(kelso_env, "ports-demo")] == taken[1:]


def test_a_second_backup_in_the_same_second_does_nothing(kelso_env, monkeypatch):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  frozen = backup_lib.now()
  monkeypatch.setattr(backup_lib, "now", lambda: frozen)
  _back_up(kelso_env, "ports-demo")
  again = kelso_env.run("backup", "run", "ports-demo")
  assert again.returncode == 1
  assert "within this second; no action taken" in again.stderr
  assert len(_backups(kelso_env, "ports-demo")) == 1


def _scheduled(kelso_env) -> KelsoCtx:
  config = kelso_env.config
  config.write_text(config.read_text() + '\n[backup]\nschedule = "0 3 * * *"\n')
  return _ctx(kelso_env)


def test_without_a_schedule_no_backup_is_ever_due(kelso_env):
  ctx = _ctx(kelso_env)
  assert ctx.config.backup.schedule is None
  started = datetime(2026, 10, 7, 12, 0)
  assert next_backup_at(ctx, since=started) is None


def test_dev_mode_pauses_the_host_schedule_but_allows_manual_backups(kelso_env):
  _scheduled(kelso_env)
  config = kelso_env.config
  original = config.read_text()
  config.write_text("dev_mode = true\n" + original)
  ctx = _ctx(kelso_env)
  started = datetime(2026, 10, 7, 12, 0)
  assert next_backup_at(ctx, since=started) is None
  assert "paused by dev_mode" in kelso_env.run("backup").stdout
  assert backup_ops.run_backups(ctx, reason=backup_lib.SCHEDULED) is None
  assert kelso_env.run("load", BASIC).returncode == 0
  _back_up(kelso_env, BASIC)
  config.write_text(original)
  assert next_backup_at(_ctx(kelso_env), since=started) == datetime(2026, 10, 8, 3)


def test_dev_apps_are_excluded_even_after_dev_mode_is_switched_off(kelso_env):
  config = kelso_env.config
  original = config.read_text()
  config.write_text("dev_mode = true\n" + original)
  source = kelso_env.local_repo / f"{BASIC}.klso"
  assert kelso_env.run("load", "--dev", str(source)).returncode == 0
  config.write_text(original)
  ctx = _ctx(kelso_env)
  view = app_view(BASIC, ctx)
  assert "dev" in view["lists"]
  assert all(not v["backup"] for v in view["volumes"])
  skipped = kelso_env.run("backup", "run", BASIC)
  assert skipped.returncode == 0
  assert f"Skipping backup of {BASIC} in development mode" in skipped.stderr
  assert not skipped.stdout
  repo = backup_lib.repository(ctx)
  assert not repo.exists()
  assert kelso_env.run("load", "ports-demo").returncode == 0
  result = backup_ops.run_backups(ctx, reason=backup_lib.SCHEDULED)
  assert not result.failed
  assert result.backed_up == ["ports-demo"]
  assert not _backups(kelso_env, BASIC)
  [state] = backup_lib.state_backups(repo)
  root = repo.repo / "trees" / state.id / "kelso/state"
  assert not (root / "apps" / f"{BASIC}.logtab").exists()
  assert not (root / "repos/local" / source.name).exists()
  assert (root / "apps/ports-demo.logtab").exists()
  assert (root / "repos/local/ports-demo.klso").is_dir()


@pytest.mark.parametrize(
  "action, label", [("update", "pre-deploy"), ("restore", "pre-restore")]
)
def test_dev_apps_skip_the_safety_backup_and_continue(kelso_env, action, label):
  assert kelso_env.run("load", BASIC).returncode == 0
  before = _back_up(kelso_env, BASIC)
  config = kelso_env.config
  config.write_text("dev_mode = true\n" + config.read_text())
  source = kelso_env.local_repo / f"{BASIC}.klso"
  assert kelso_env.run("load", "--dev", str(source)).returncode == 0
  if action == "restore":
    declined = kelso_env.run("restore", BASIC, before, input="n\n", tty=True)
    assert "replaced without a backup" in declined.stdout
    result = kelso_env.run("restore", BASIC, before, "-y")
  else:
    result = kelso_env.run("update", BASIC)
  assert result.returncode == 0, result.stderr
  assert (
    f"Skipping automatic {label} backup of {BASIC} in development mode" in result.stderr
  )
  assert "holds the version it replaced" not in result.stdout
  assert _ctx(kelso_env).dev_source(BASIC) is None
  assert [b.id for b in _backups(kelso_env, BASIC)] == [before]


def test_the_schedule_is_due_once_its_time_passes(kelso_env):
  ctx = _scheduled(kelso_env)
  started = datetime(2026, 10, 7, 12, 0)
  assert next_backup_at(ctx, since=started) == datetime(2026, 10, 8, 3, 0)


def _record(ctx: KelsoCtx, reason: str, time: str, *failed: str, finished=True):
  run = {
    "run": time,
    "time": time,
    "reason": reason,
    "everything": True,
    "finished": finished,
    "backed_up": [],
    "failed": list(failed),
  }
  with ctx.kelso_lock("test") as db:
    db.record_backup_run(run, succeeded=backup_lib.succeeded(run))


def test_a_scheduled_run_resets_the_clock(kelso_env):
  ctx = _scheduled(kelso_env)
  _record(ctx, "scheduled", datetime(2026, 10, 8, 3, 0).astimezone().isoformat())
  started = datetime(2026, 10, 1)
  assert next_backup_at(ctx, since=started) == datetime(2026, 10, 9, 3, 0)


NIGHT_1, NIGHT_2, MORNING = (
  "2026-10-06T03:00:00Z",
  "2026-10-07T03:00:00Z",
  "2026-10-07T09:00:00Z",
)


@pytest.mark.parametrize(
  "config, runs, failures, last_ok",
  [
    pytest.param(
      "",
      [
        ("scheduled", NIGHT_1),
        ("scheduled", NIGHT_2, "a: disk full"),
        ("manual", MORNING),
      ],
      ["a: disk full"],
      NIGHT_1,
      id="manual-success-leaves-scheduled-failure",
    ),
    pytest.param(
      "",
      [("scheduled", NIGHT_1, "a: disk full"), ("scheduled", NIGHT_2)],
      [],
      NIGHT_2,
      id="scheduled-success-clears-it",
    ),
    pytest.param(
      "",
      [("scheduled", NIGHT_1, "a: disk full")],
      ["a: disk full"],
      None,
      id="never-succeeded",
    ),
    pytest.param("", [], [], None, id="awaiting-first-run"),
    pytest.param(
      "drop-schedule",
      [("scheduled", NIGHT_1, "a: disk full")],
      [],
      None,
      id="schedule-disabled",
    ),
    pytest.param(
      "dev_mode",
      [("scheduled", NIGHT_1, "a: disk full")],
      [],
      None,
      id="paused-by-dev-mode",
    ),
  ],
)
def test_backup_health_keeps_the_scheduled_outcome(
  kelso_env, config, runs, failures, last_ok
):
  ctx = _scheduled(kelso_env)
  for reason, time, *failed in runs:
    _record(ctx, reason, time, *failed)
  text = kelso_env.config.read_text()
  if config == "drop-schedule":
    kelso_env.config.write_text(text.replace('schedule = "0 3 * * *"', ""))
  elif config == "dev_mode":
    kelso_env.config.write_text("dev_mode = true\n" + text)
  ctx = _ctx(kelso_env)

  health = backup_lib.backup_health(ctx)
  assert health.scheduled_failures == failures
  assert (health.last_scheduled_ok or {}).get("time") == last_ok
  assert (health.next_at is None) == (config != "")
  assert health.overdue == bool(runs and not config)
  doctor = kelso_env.run("doctor").stdout
  status = next(
    line for line in kelso_env.run("status").stdout.splitlines() if "Backups" in line
  )
  shown = kelso_env.run("backup").stdout
  if failures:
    since = f"ran at {NIGHT_1}" if last_ok else "None has succeeded yet"
    assert "the scheduled backup at" in doctor
    assert "failed: a: disk full." in doctor and since in doctor
    assert "Another was due at" in doctor
    assert "(overdue)" in shown
    assert "1 failed" in status
    assert "1 failed" in next(r for r in shown.splitlines() if "Last scheduled" in r)
    assert "failed: " in shown and "a: disk full" in shown
  else:
    assert "scheduled backup" not in doctor
  if not config and not failures:
    assert "failed" not in status + shown
  if not runs and not config:
    assert "Last scheduled  none yet" in shown
  if config:
    assert "Last scheduled" not in shown
  if config == "dev_mode":
    assert "paused by dev_mode" in shown + status
  assert backups_view(ctx)["scheduled_failures"] == failures


@pytest.fixture
def run_ids(monkeypatch):
  ids = iter(f"20261215-0300{n:02}" for n in range(60))
  monkeypatch.setattr(backup_lib, "run_id", lambda: next(ids))


@pytest.mark.parametrize("step", ["backup_app", "backup_state"])
def test_an_interrupted_scheduled_run_is_not_a_success(
  kelso_env, monkeypatch, run_ids, step
):
  ctx = _scheduled(kelso_env)
  assert kelso_env.run("load", "ports-demo").returncode == 0
  assert backup_ops.run_backups(ctx, reason=backup_lib.SCHEDULED).failed == []
  ok = ctx.kelso_db.last_backup_run(backup_lib.SCHEDULED, succeeded=True)

  def interrupted(*_, **__):
    raise KeyboardInterrupt

  monkeypatch.setattr(backup_ops, step, interrupted)
  with pytest.raises(KeyboardInterrupt):
    backup_ops.run_backups(ctx, reason=backup_lib.SCHEDULED)
  health = backup_lib.backup_health(ctx)
  assert health.last_scheduled["run"] != ok["run"]
  assert health.scheduled_failures == ["it did not finish"]
  assert health.last_scheduled_ok == ok


def _break(kelso_env, monkeypatch, step):
  if step == "destination":
    backups = kelso_env.root / "backups"
    if backups.exists():
      backups.rmdir()
    backups.symlink_to(kelso_env.root / "gone")
    return

  def broken(*_, **__):
    raise RuntimeError(f"{step} broke")

  monkeypatch.setattr(backup_lib, step, broken)


@pytest.mark.parametrize(
  "step, raises, failure",
  [
    ("destination", ValueError, "which is not there"),
    ("create_repository", RuntimeError, "create_repository broke"),
    ("forget_expired", None, "forget expired backups: forget_expired broke"),
  ],
)
def test_a_scheduled_run_that_fails_is_recorded(
  kelso_env, monkeypatch, step, raises, failure
):
  ctx = _scheduled(kelso_env)
  _break(kelso_env, monkeypatch, step)
  if raises:
    with pytest.raises(raises):
      backup_ops.run_backups(ctx, reason=backup_lib.SCHEDULED)
  else:
    assert backup_ops.run_backups(ctx, reason=backup_lib.SCHEDULED).failed
  health = backup_lib.backup_health(ctx)
  [recorded] = health.scheduled_failures
  assert failure in recorded
  assert health.next_at > datetime.now()
  if step == "destination":
    assert "not there" in health.problem
    assert ".." not in kelso_env.run("doctor").stdout


def test_a_run_with_many_failures_still_fits_its_record(kelso_env, monkeypatch):
  ctx = _scheduled(kelso_env)
  apps = [AppID(f"io.example.app{n}") for n in range(8)]
  monkeypatch.setattr(backup_lib, "backed_up_apps", lambda _: apps)

  def failing(app, *_, **__):
    raise RuntimeError('a "quoted" restic error ' * 40)

  monkeypatch.setattr(backup_ops, "backup_app", failing)
  result = backup_ops.run_backups(ctx, reason=backup_lib.SCHEDULED)
  assert len(result.failed) == 8
  *shown, more = backup_lib.backup_health(ctx).scheduled_failures
  assert shown and shown[0].startswith("io.example.app0: ")
  assert more == f"and {8 - len(shown)} more"


def test_a_colon_in_a_path_is_refused(tmp_path):
  odd = tmp_path / "we:ird"
  odd.mkdir()
  with pytest.raises(ValueError) as raised:
    run_as_root("do the thing", "true", [odd])
  assert "colon" in str(raised.value)


def test_doctor_notes_backups_on_kelsos_own_disk(kelso_env):
  quiet = kelso_env.run("doctor")
  assert "same disk as kelso" not in quiet.stdout + quiet.stderr

  (kelso_env.root / "backups").mkdir(exist_ok=True)
  noted = kelso_env.run("doctor")
  assert "same disk as kelso" in noted.stdout + noted.stderr
  assert noted.returncode == 0


def test_the_config_form_and_backup_agree_on_bulk_selection(kelso_env):
  from kelso.lib.configflow import ConfigResponse
  from kelso.lib.configflow.app import app_config_request
  from kelso.operations.config import apply_app_config

  _write_bundle(kelso_env, "bulk-demo", BULK_APP)
  assert kelso_env.run("load", "bulk-demo").returncode == 0
  ctx = _ctx(kelso_env)
  spec = ctx.loaded_spec("bulk-demo")
  assert app_config_request(spec, ctx).field("backup.movies").value == "off"
  for setting in ("on", "off"):
    written = apply_app_config(spec, ConfigResponse({"backup.movies": setting}), ctx)
    assert written == ["backup.movies"]
    assert app_config_request(spec, ctx).field("backup.movies").value == setting
    volumes = {v["name"]: v for v in app_view(spec.app, ctx)["volumes"]}
    assert volumes["movies"]["backup"] == (setting == "on")
    assert bool(backup_lib.bulk_sources(ctx, spec.app)) == (setting == "on")
    assert volumes["movies"]["backup_reason"] == f"backup.movies={setting}"
    assert volumes["logs"]["backup"] is False


def test_restic_hands_the_repository_back_to_kelsos_user(kelso_env):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  _back_up(kelso_env, "ports-demo")
  uid_gid = f"{os.getuid()}:{os.getgid()}"
  root_calls, user_calls = [], []
  for args in _runs(kelso_env, RESTIC_IMAGE):
    if "-c" in args:
      root_calls.append(args)
      assert f"KELSO_UID={os.getuid()}" in args
      assert f"KELSO_GID={os.getgid()}" in args
      script = args[args.index("-c") + 1]
      assert script.startswith('restic "$@"; status=$?;')
      assert (
        'find /repo /cache -user 0 -exec chown "$KELSO_UID:$KELSO_GID" {} +' in script
      )
      assert script.endswith("exit $status")
    else:
      user_calls.append(args)
      assert "-u" in args and args[args.index("-u") + 1] == uid_gid
  assert root_calls and user_calls


def test_space_check_skips_dry_run_when_recent_metrics_have_headroom(
  kelso_env, monkeypatch
):
  from kelso.lib.metric import record_volume_sizes

  assert kelso_env.run("load", BASIC).returncode == 0
  (kelso_env.volumes_root / "data" / BASIC / "config" / "db.txt").write_text("x" * 5000)
  record_volume_sizes(_ctx(kelso_env))
  monkeypatch.setattr(backup_lib, "free_bytes", lambda _path: 500 * 1024 * 1024)

  _back_up(kelso_env, BASIC)
  assert not any("--dry-run" in args for args in _runs(kelso_env, RESTIC_IMAGE))


def test_space_check_falls_back_to_dry_run_when_free_space_is_tight(
  kelso_env, monkeypatch
):
  from kelso.lib.metric import record_volume_sizes

  assert kelso_env.run("load", BASIC).returncode == 0
  (kelso_env.volumes_root / "data" / BASIC / "config" / "db.txt").write_text("x" * 5000)
  record_volume_sizes(_ctx(kelso_env))
  monkeypatch.setattr(backup_lib, "free_bytes", lambda _path: 10 * 1024 * 1024)

  _back_up(kelso_env, BASIC)
  assert any("--dry-run" in args for args in _runs(kelso_env, RESTIC_IMAGE))


def test_a_backup_says_what_restic_is_doing(kelso_env):
  assert kelso_env.run("load", "ports-demo").returncode == 0
  taken = kelso_env.run("backup", "run", "ports-demo")
  assert "restic: back up ports-demo" in taken.stderr
  assert "files," in taken.stderr and " new of " in taken.stderr
  assert "throwaway" not in taken.stderr


@pytest.mark.parametrize("backup_first", [True, False])
def test_restore_refuses_if_app_starts_after_plan(kelso_env, backup_first):
  app_id = AppID("routes-demo")
  assert kelso_env.start(app_id, "subdomain=photos").returncode == 0
  backup_id = _back_up(kelso_env, app_id)
  assert kelso_env.run("stop", app_id).returncode == 0
  assert kelso_env.run("config", app_id, "subdomain=albums").returncode == 0
  marker = kelso_env.run_root / app_id / "app_bundle" / "marker.txt"
  marker.write_text("current")

  ctx = _ctx(kelso_env)
  restic = backup_lib.repository(ctx)
  plan = restore_plan(app_id, backup_id, backup_lib.backups(restic, app_id))

  assert kelso_env.run("start", app_id).returncode == 0
  before_calls = len(kelso_env.docker_log.read_text().splitlines())
  before_backups = _backups(kelso_env, app_id)

  with pytest.raises(ValueError, match=f"kelso stop {app_id}"):
    restore(plan, ctx, restic, backup_first=backup_first)

  after_calls = [
    json.loads(line)["args"]
    for line in kelso_env.docker_log.read_text().splitlines()[before_calls:]
  ]
  assert not any(
    args[:2] in (["compose", "stop"], ["compose", "down"]) for args in after_calls
  )
  assert not any(ROOTFS_IMAGE in args for args in after_calls)
  assert _backups(kelso_env, app_id) == before_backups
  assert kelso_env.run("config", app_id, "subdomain").stdout.strip() == "albums"
  assert marker.read_text() == "current"


def test_container_state_errors_leave_the_loaded_app_intact(kelso_env, monkeypatch):
  import subprocess

  import kelso.lib.docker as docker_lib
  from kelso.operations.recover import purge
  from kelso.operations.restore import restore_preview
  from kelso.operations.run import reload_app

  app_id = AppID("ports-demo")
  assert kelso_env.run("load", app_id).returncode == 0
  backup_id = _back_up(kelso_env, app_id)
  ctx = _ctx(kelso_env)
  restic = backup_lib.repository(ctx)
  plan = restore_plan(app_id, backup_id, backup_lib.backups(restic, app_id))

  real_run = docker_lib.subprocess.run

  def failing_ps(argv, *args, **kwargs):
    if argv[:2] == ["docker", "ps"]:
      return subprocess.CompletedProcess(
        argv, 1, "", "Cannot connect to the Docker daemon"
      )
    return real_run(argv, *args, **kwargs)

  monkeypatch.setattr(docker_lib.subprocess, "run", failing_ps)
  marker = ctx.loaded_paths(app_id).bundle_path_in_run / "marker"
  marker.write_text("original")
  bundle = ctx.inventory.bundle(app_id).path
  for operation in (
    lambda: restore_preview(plan, ctx, restic),
    lambda: restore(plan, ctx, restic),
    lambda: reload_app(app_id, bundle, ctx),
    lambda: purge(ctx),
  ):
    with pytest.raises(
      docker_lib.DockerError, match="Cannot connect to the Docker daemon"
    ):
      operation()
    assert marker.read_text() == "original"


def test_restore_safety_backup_preserves_excluded_bulk_being_replaced(
  kelso_env, monkeypatch
):
  _write_bundle(kelso_env, "bulk-demo", BULK_APP)
  assert kelso_env.run("load", "bulk-demo").returncode == 0
  movie = kelso_env.volumes_root / "bulk" / "bulk-demo" / "movies" / "film.mkv"
  movie.write_text("A")
  assert kelso_env.run("config", "bulk-demo", "backup.movies=on").returncode == 0
  backup_a = _back_up(kelso_env, "bulk-demo")

  movie.write_text("B" * 4000)
  assert kelso_env.run("config", "bulk-demo", "backup.movies=off").returncode == 0

  # Larger than config+data alone, smaller than the replaced bulk volume.
  with monkeypatch.context() as patch:
    patch.setattr(backup_lib, "free_bytes", lambda _path: 2000)
    refused = kelso_env.run("restore", "bulk-demo", backup_a, "-y")
  assert refused.returncode == 1
  assert "Not enough space" in refused.stderr
  assert movie.read_text() == "B" * 4000

  restored = kelso_env.run("restore", "bulk-demo", backup_a, "-y")
  assert restored.returncode == 0, restored.stderr
  assert movie.read_text() == "A"

  [pre] = [b for b in _backups(kelso_env, "bulk-demo") if b.reason == "pre-restore"]
  assert "bulk" in pre.snapshots

  undo = kelso_env.run("restore", "bulk-demo", pre.id, "-y")
  assert undo.returncode == 0, undo.stderr
  assert movie.read_text() == "B" * 4000
  assert kelso_env.run("config", "bulk-demo", "backup.movies").stdout.strip() == "off"


def test_restore_refuses_to_overwrite_orphan_volumes_without_config(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  db = kelso_env.volumes_root / "data" / BASIC / "config" / "db.txt"
  db.write_text("v1")
  backup_id = _back_up(kelso_env, BASIC)

  db.write_text("v2")
  shutil.rmtree(kelso_env.run_root / BASIC)
  kelso_env.app_logtab(BASIC).unlink()

  refused = kelso_env.run("restore", BASIC, backup_id, "-y")
  assert refused.returncode == 1
  assert "--no-backup" in refused.stderr
  assert db.read_text() == "v2"
  assert [b.id for b in _backups(kelso_env, BASIC)] == [backup_id]

  forced = kelso_env.run("restore", BASIC, backup_id, "-y", "--no-backup")
  assert forced.returncode == 0, forced.stderr
  assert db.read_text() == "v1"


def test_restore_preview_shows_manifest_diff_volumes_and_hides_secrets(kelso_env):
  v1 = """\
[app]
version = "1.1"
network_mode = "open"

[config]
site_name = { default = "Notes" }
api_key = { secret = true, default = "{hex:16}" }

[volumes]
db = { kind = "data" }
attachments = { kind = "bulk" }

[run.main]
image = "alpine:latest"
volumes = { db = "/db", attachments = "/attachments" }
"""
  v2 = v1.replace('version = "1.1"', 'version = "1.3"').replace(
    'site_name = { default = "Notes" }',
    'site_name = { default = "Notes" }\nenable_sharing = { default = "true" }',
  )
  manifest = _write_bundle(kelso_env, "notes", v1)
  assert kelso_env.run("load", "notes").returncode == 0
  assert kelso_env.run("config", "notes", "backup.attachments=on").returncode == 0
  assert kelso_env.run("config", "notes", "site_name=PrivateValue").returncode == 0
  secret = _ctx(kelso_env).app_store("notes").stored_config("api_key").value
  assert secret
  backup_v1 = _back_up(kelso_env, "notes")

  # Repo moves ahead of both loaded (1.3) and backup (1.1).
  manifest.write_text(v2)
  assert kelso_env.run("update", "notes").returncode == 0
  manifest.write_text(v2.replace('version = "1.3"', 'version = "2.0"'))
  (kelso_env.volumes_root / "data" / "notes" / "extra").mkdir()

  declined = kelso_env.run("restore", "notes", backup_v1, input="n\n", tty=True)
  assert declined.returncode == 0, declined.stderr
  out = declined.stdout
  assert f"Restore notes from {backup_v1}" in out
  assert "1.3 → 1.1" in out
  assert "db (kept: extra)" in out
  assert "attachments" in out
  assert "Host folders" in out and "unchanged" in out
  assert "Configuration" in out and "replaced" in out
  assert "Safety backup" in out and "taken before restore" in out
  assert '~ app.version = "1.3" → "1.1"' in out
  assert "- config.enable_sharing" in out
  assert "2.0" not in out
  assert "PrivateValue" not in out
  assert secret not in out

  accepted = kelso_env.run("restore", "notes", backup_v1, input="y\n", tty=True)
  assert accepted.returncode == 0, accepted.stderr
  assert f"Restored notes from backup {backup_v1}" in accepted.stdout
  assert "kelso start notes" in accepted.stdout
  match = re.search(r"Safety backup: (\S+)", accepted.stdout)
  assert match is not None
  safety_id = match.group(1)
  assert f"kelso restore notes {safety_id}" in accepted.stdout


def test_restore_repairs_broken_current_manifest_and_handles_unloaded_backup(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  db = kelso_env.volumes_root / "data" / BASIC / "config" / "db.txt"
  db.write_text("before-break")
  backup_loaded = _back_up(kelso_env, BASIC)

  db.write_text("during-break")
  (kelso_env.run_root / BASIC / "app_bundle" / "manifest.toml").write_text("bad = [")
  repaired = kelso_env.run("restore", BASIC, backup_loaded, input="y\n", tty=True)
  assert repaired.returncode == 0, repaired.stderr
  assert "Current loaded manifest is unreadable" in repaired.stdout
  assert "data and config only" in repaired.stdout
  assert "leaves" in repaired.stdout and "unloaded" in repaired.stdout
  assert _ctx(kelso_env).loaded_spec(BASIC) is not None
  assert db.read_text() == "before-break"

  # Execute the advertised undo command: it must succeed and recover the previous data.
  match = re.search(rf"kelso restore {re.escape(BASIC)} (\S+)", repaired.stdout)
  assert match is not None
  undo_id = match.group(1).rstrip("`")
  undone = kelso_env.run("restore", BASIC, undo_id, "-y")
  assert undone.returncode == 0, undone.stderr
  assert db.read_text() == "during-break"
  assert not (kelso_env.run_root / BASIC).exists()
  assert f"kelso load {BASIC}" in undone.stdout

  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("unload", BASIC, "-y").returncode == 0
  backup_unloaded = _back_up(kelso_env, BASIC)
  assert kelso_env.run("load", BASIC).returncode == 0
  restored = kelso_env.run("restore", BASIC, backup_unloaded, input="y\n", tty=True)
  assert restored.returncode == 0, restored.stderr
  assert "taken while unloaded" in restored.stdout
  assert f"kelso load {BASIC}" in restored.stdout
  assert not (kelso_env.run_root / BASIC).exists()


def test_restore_fails_cleanly_on_malformed_saved_bundle(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  db = kelso_env.volumes_root / "data" / BASIC / "config" / "db.txt"
  db.write_text("good")
  backup_id = _back_up(kelso_env, BASIC)

  [snap_id] = _backups(kelso_env, BASIC)[0].snapshots.values()
  saved = (
    kelso_env.root
    / "backups"
    / "trees"
    / snap_id
    / "kelso/app"
    / BASIC
    / "app_bundle/manifest.toml"
  )
  saved.write_text("broken = [")

  db.write_text("live-data")
  before_runs = len(_runs(kelso_env, RESTIC_IMAGE))
  preview_blocked = kelso_env.run("restore", BASIC, backup_id, input="y\n", tty=True)
  assert preview_blocked.returncode == 1
  assert "nothing was changed" in preview_blocked.stderr
  assert not any(
    "restore" in args for args in _runs(kelso_env, RESTIC_IMAGE)[before_runs:]
  )

  failed = kelso_env.run("restore", BASIC, backup_id, "-y")
  assert failed.returncode == 1
  assert "invalid manifest; nothing was changed" in failed.stderr
  assert db.read_text() == "live-data"
  assert len(_backups(kelso_env, BASIC)) == 1


def test_restore_failures_after_writes_preserve_safety_id(kelso_env, monkeypatch):
  from kelso.operations import restore as restore_ops

  assert kelso_env.run("load", "ports-demo").returncode == 0
  backup_id = _back_up(kelso_env, "ports-demo")

  def boom(_spec, _ctx):
    raise RuntimeError("compose exploded")

  monkeypatch.setattr(restore_ops, "materialize", boom)
  failed = kelso_env.run("restore", "ports-demo", backup_id, "-y")
  assert failed.returncode == 1
  [pre] = [b for b in _backups(kelso_env, "ports-demo") if b.reason == "pre-restore"]
  assert "kelso load ports-demo" in failed.stderr
  assert f"kelso restore ports-demo {pre.id}" in failed.stderr


def test_restore_optional_preview_failure_does_not_block_recovery(
  kelso_env, monkeypatch
):
  from kelso.cli import restore as restore_cli
  from kelso.lib.restic import Restic, ResticError

  assert kelso_env.run("load", BASIC).returncode == 0
  backup_id = _back_up(kelso_env, BASIC)

  # A restic.dump failure during preview warns without blocking interactive restore.
  with monkeypatch.context() as patch:
    patch.setattr(
      Restic,
      "dump",
      lambda *_, **__: (_ for _ in ()).throw(ResticError("transient dump error")),
    )
    restored = kelso_env.run("restore", BASIC, backup_id, input="y\n", tty=True)
  assert restored.returncode == 0, restored.stderr
  assert "Could not preview saved manifest" in restored.stdout
  assert f"Restored {BASIC} from backup {backup_id}" in restored.stdout

  # An unexpected preview error also falls back without blocking recovery.
  def broken_preview(*_, **__):
    raise RuntimeError("preview exploded")

  monkeypatch.setattr(restore_cli, "restore_preview", broken_preview)
  restored2 = kelso_env.run("restore", BASIC, backup_id, input="y\n", tty=True)
  assert restored2.returncode == 0, restored2.stderr
  assert "Could not build restore preview" in restored2.stderr
  assert f"Restored {BASIC} from backup {backup_id}" in restored2.stdout


def test_backup_delete_and_restore_prefer_exact_id_and_refuse_ambiguous_short_names(
  kelso_env,
):
  simple = (
    '[app]\nversion = "1.0"\nnetwork_mode = "open"\n'
    '[run.main]\nimage = "alpine:latest"\n'
  )
  _write_bundle(kelso_env, "basic-features", simple)
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("load", "basic-features").returncode == 0
  taken = kelso_env.run("backup", "run")
  assert taken.returncode == 0, taken.stderr
  run_id = taken.stdout.split("Backup ")[1].split()[0]

  # Unload and remove `basic-features` from the repo so only `net.klso.basic-features`
  # stays loaded; deleting `basic-features` must still target the exact ID.
  assert kelso_env.run("unload", "basic-features", "-y").returncode == 0
  shutil.rmtree(kelso_env.local_repo / "basic-features.klso")
  deleted = kelso_env.run("backup", "delete", "basic-features", run_id)
  assert deleted.returncode == 0, deleted.stderr
  assert _backups(kelso_env, "basic-features") == []
  assert [b.id for b in _backups(kelso_env, BASIC)] == [run_id]

  # Two apps sharing a stem (one unloaded, one loaded) must refuse ambiguous short names.
  _write_bundle(kelso_env, "io.a.dup", simple)
  _write_bundle(kelso_env, "io.b.dup", simple)
  assert kelso_env.run("load", "io.a.dup").returncode == 0
  assert kelso_env.run("load", "io.b.dup").returncode == 0
  dup_run = kelso_env.run("backup", "run", "io.a.dup", "io.b.dup")
  assert dup_run.returncode == 0, dup_run.stderr
  dup_id = dup_run.stdout.split("Backup ")[1].split()[0]
  assert kelso_env.run("unload", "io.a.dup", "-y").returncode == 0
  shutil.rmtree(kelso_env.local_repo / "io.a.dup.klso")

  ambiguous = kelso_env.run("backup", "delete", "dup", dup_id)
  assert ambiguous.returncode == 1
  assert "Multiple apps matching" in ambiguous.stderr
  assert "io.a.dup" in ambiguous.stderr and "io.b.dup" in ambiguous.stderr


def test_restore_picker_lists_and_selects_by_short_name(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  db = kelso_env.volumes_root / "data" / BASIC / "config" / "db.txt"
  db.write_text("first")
  b1 = _back_up(kelso_env, BASIC)
  db.write_text("second")
  b2 = _back_up(kelso_env, BASIC)

  # A same-named local folder must not redirect `kelso restore <app>` to host recovery.
  (kelso_env.root / "basic-features").mkdir()

  listed = kelso_env.run("backup", "list", "basic-features")
  assert listed.returncode == 0, listed.stderr
  assert b1 in listed.stdout and b2 in listed.stdout and "config" in listed.stdout

  non_tty = kelso_env.run("restore", "basic-features")
  assert non_tty.returncode == 2
  assert b1 in non_tty.stdout and b2 in non_tty.stdout
  assert f"kelso restore {BASIC} <backup>" in non_tty.stderr

  cancelled = kelso_env.run("restore", "basic-features", input="\n", tty=True)
  assert cancelled.returncode == 0, cancelled.stderr
  assert "Nothing restored." in cancelled.stdout

  before_runs = len(_runs(kelso_env, RESTIC_IMAGE))
  picked = kelso_env.run("restore", "basic-features", input="2\ny\n", tty=True)
  assert picked.returncode == 0, picked.stderr
  assert f"Restored {BASIC} from backup {b1}" in picked.stdout
  assert db.read_text() == "first"
  snapshot_calls = [
    args for args in _runs(kelso_env, RESTIC_IMAGE)[before_runs:] if "snapshots" in args
  ]
  assert len(snapshot_calls) == 2  # once to pick/plan/preview, once in safety backup
