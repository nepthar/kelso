import json
import sys
from pathlib import Path

BASIC = "net.klso.basic-features"


def _allow_dev(kelso_env) -> None:
  kelso_env.config.write_text("dev_mode = true\n" + kelso_env.config.read_text())


def _source(kelso_env, app_id: str = BASIC) -> Path:
  return kelso_env.local_repo / f"{app_id}.klso"


def _load_dev(kelso_env, app_id: str = BASIC):
  _allow_dev(kelso_env)
  loaded = kelso_env.run("load", "--dev", str(_source(kelso_env, app_id)))
  assert loaded.returncode == 0, loaded.stderr
  return loaded


def test_dev_load_is_refused_until_the_root_allows_it(kelso_env):
  refused = kelso_env.run("load", "--dev", str(_source(kelso_env)))

  assert refused.returncode != 0
  assert f"add `dev_mode = true` to {kelso_env.config}" in refused.stderr
  assert not (kelso_env.run_root / BASIC).exists()


def test_dev_load_links_app_folders_to_the_bundle_and_copies_only_the_manifest(
  kelso_env,
):
  source = _source(kelso_env)
  loaded = _load_dev(kelso_env)

  run_dir = kelso_env.run_root / BASIC
  assert [p.name for p in (run_dir / "app_bundle").iterdir()] == ["manifest.toml"]
  assert (run_dir / "volumes" / "app" / "bin").resolve() == source / "bin"
  assert f"as a dev app: its app folders are linked to {source}" in loaded.stdout

  status = kelso_env.run("status", BASIC, "--all").stdout
  assert "Excluded from backup — Development app" in status
  assert "Development apps aren't backed up." in status

  (source / "bin" / "new.sh").write_text("echo new\n")
  assert (run_dir / "volumes" / "app" / "bin" / "new.sh").is_file()


def test_dev_load_accepts_a_link_out_of_the_bundle(kelso_env):
  venv = _source(kelso_env) / ".venv" / "bin"
  venv.mkdir(parents=True)
  (venv / "python").symlink_to(sys.executable)
  _load_dev(kelso_env)


def test_dev_load_takes_a_bundle_folder_by_path(kelso_env):
  _allow_dev(kelso_env)

  by_id = kelso_env.run("load", "--dev", BASIC)
  assert by_id.returncode != 0
  assert "--dev takes the path to a bundle folder, not an app id" in by_id.stderr

  markdown = kelso_env.root / "md-demo.klso.md"
  markdown.write_text(
    '```toml klso_path="manifest.toml"\n'
    '[app]\nversion = "1"\nnetwork_mode = "open"\n\n'
    '[run.main]\nimage = "alpine:latest"\n'
    "```\n"
  )
  by_file = kelso_env.run("load", "--dev", str(markdown))
  assert by_file.returncode != 0
  assert "is not a folder. Load it without --dev." in by_file.stderr


def test_loading_without_dev_copies_the_bundle_again(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  switched = _load_dev(kelso_env)
  assert "excludes it from future backups" in switched.stderr

  frozen = kelso_env.run("load", str(_source(kelso_env)))
  assert frozen.returncode == 0, frozen.stderr
  assert "no longer a dev app" in frozen.stdout
  assert kelso_env.run("backup", "run", BASIC).returncode == 0

  run_dir = kelso_env.run_root / BASIC
  bundle_copy = run_dir / "app_bundle"
  assert (run_dir / "volumes" / "app" / "bin").resolve() == bundle_copy / "bin"
  assert "dev" not in kelso_env.run("ps").stdout


def test_dev_load_leaves_routes_unassigned(kelso_env):
  _load_dev(kelso_env, "routes-demo")
  assert "photos.kelso.localhost" not in kelso_env.run("status", "routes-demo").stdout

  assigned = kelso_env.run("config", "routes-demo", "route.main=web")
  assert assigned.returncode == 0, assigned.stderr
  again = kelso_env.run("load", "--dev", str(_source(kelso_env, "routes-demo")))
  assert again.returncode == 0, again.stderr
  assert "photos.kelso.localhost" in kelso_env.run("status", "routes-demo").stdout


def test_start_dev_loads_a_dev_app_but_does_not_convert_a_loaded_one(kelso_env):
  _allow_dev(kelso_env)
  source = _source(kelso_env, "ports-demo")

  started = kelso_env.run("start", "--dev", str(source))
  assert started.returncode == 0, started.stderr
  assert "dev" in kelso_env.run("ps").stdout

  assert kelso_env.start(BASIC, "admin_user=me").returncode == 0
  refused = kelso_env.run("start", "--dev", str(_source(kelso_env)))
  assert refused.returncode != 0
  assert f"kelso load --dev {_source(kelso_env)}" in refused.stderr


def test_a_dev_app_does_not_start_once_its_bundle_folder_is_gone(kelso_env):
  _load_dev(kelso_env, "ports-demo")
  source = _source(kelso_env, "ports-demo")
  source.rename(source.with_name("moved.klso"))

  started = kelso_env.run("start", "ports-demo")
  assert started.returncode != 0
  assert f"its bundle folder {source} is gone" in started.stderr
  assert "kelso load --dev <path>" in started.stderr


def test_dev_apps_are_marked_and_doctor_warns_where_they_are_not_allowed(kelso_env):
  source = _source(kelso_env)
  _load_dev(kelso_env)

  status = kelso_env.run("status", BASIC).stdout
  assert f"dev app; its app folders are linked to {source}" in status
  as_json = json.loads(kelso_env.run("status", BASIC, "--json").stdout)
  assert as_json["dev"] == str(source)
  assert "DEV APP" not in kelso_env.run("doctor").stdout

  kelso_env.config.write_text(
    kelso_env.config.read_text().replace("dev_mode = true\n", "")
  )
  doctor = kelso_env.run("doctor").stdout
  assert "DEV APP ON A ROOT THAT DOES NOT ALLOW THEM" in doctor
  assert f"kelso load {source}" in doctor


def test_purging_a_dev_app_leaves_its_bundle_folder_alone(kelso_env):
  source = _source(kelso_env)
  before = sorted(p.relative_to(source) for p in source.rglob("*"))
  _load_dev(kelso_env)

  purged = kelso_env.run("rm", "--purge", "--yes", BASIC)
  assert purged.returncode == 0, purged.stderr
  assert not (kelso_env.run_root / BASIC).exists()
  assert sorted(p.relative_to(source) for p in source.rglob("*")) == before
