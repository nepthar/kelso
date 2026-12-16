import json
import shutil
from pathlib import Path

import pytest
import yaml

from kelso.jobs import DONE
from kelso.jobs.load import LoadJob
from kelso.jobs.update import UpdateJob
from kelso.lib.config import load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import load
from kelso.lib.lifecycle.run import blank_env
from kelso.lib.run_layout import build_tag

BASIC = "net.klso.basic-features"


def _write_bundle(kelso_env, app_id: str, manifest: str) -> Path:
  bundle = kelso_env.local_repo / f"{app_id}.klso"
  bundle.mkdir(parents=True, exist_ok=True)
  (bundle / "manifest.toml").write_text(manifest)
  return bundle


def _compose(kelso_env, app_id: str) -> dict:
  return yaml.safe_load((kelso_env.run_root / app_id / "compose.yml").read_text())


def _volumes_manifest(volumes: str) -> str:
  return f"""\
[app]
version = "1"
network_mode = "open"

[volumes]
{volumes}

[run.main]
image   = "alpine:latest"
cmd     = ["true"]
volumes = {{ }}
"""


def test_load_copies_the_bundle_into_the_run_dir(kelso_env):
  app_id = "ports-demo"
  loaded = kelso_env.run("load", app_id)
  assert loaded.returncode == 0, loaded.stderr

  run_dir = kelso_env.run_root / app_id
  catalog = kelso_env.local_repo / f"{app_id}.klso"
  copied = run_dir / "app_bundle" / "manifest.toml"
  assert copied.is_file()
  assert not copied.is_symlink()
  assert copied.read_text() == (catalog / "manifest.toml").read_text()
  assert not (run_dir / "source").exists()
  assert (kelso_env.app_logtab(app_id)).is_file()
  assert (run_dir / "compose.yml").is_file()


def test_editing_the_catalog_then_reloading_recopies(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("load", app_id).returncode == 0

  catalog = kelso_env.local_repo / f"{app_id}.klso" / "manifest.toml"
  catalog.write_text(catalog.read_text().replace("Ports Demo", "Renamed"))

  assert kelso_env.run("load", app_id).returncode == 0
  assert (
    "Renamed"
    in (kelso_env.run_root / app_id / "app_bundle" / "manifest.toml").read_text()
  )


def test_editing_the_run_copy_is_lost_on_the_next_load(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("load", app_id).returncode == 0

  copied = kelso_env.run_root / app_id / "app_bundle" / "manifest.toml"
  copied.write_text(copied.read_text() + "\n# hand edit\n")
  (kelso_env.run_root / app_id / "app_bundle" / "stowaway.txt").write_text("hi")

  assert kelso_env.run("load", app_id).returncode == 0
  assert "# hand edit" not in copied.read_text()
  assert not (kelso_env.run_root / app_id / "app_bundle" / "stowaway.txt").exists()


def test_reloading_replaces_the_run_copy(kelso_env):
  app_id = "ports-demo"
  catalog = kelso_env.local_repo / f"{app_id}.klso"
  (catalog / "ui").mkdir()
  (catalog / "ui" / "page.html").write_text("one")
  (catalog / "shape").mkdir()
  assert kelso_env.run("load", app_id).returncode == 0

  run_copy = kelso_env.run_root / app_id / "app_bundle"
  (catalog / "ui" / "page.html").write_text("two")
  (catalog / "shape").rmdir()
  (catalog / "shape").write_text("now a file")

  assert kelso_env.run("load", app_id).returncode == 0
  assert (run_copy / "ui" / "page.html").read_text() == "two"
  assert (run_copy / "shape").read_text() == "now a file"


def test_load_preserves_config_and_volume_contents(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0

  payload = kelso_env.volumes_root / "data" / BASIC / "config" / "state.txt"
  payload.write_text("precious")

  assert kelso_env.run("load", BASIC).returncode == 0

  got = kelso_env.run("config", BASIC, "admin_user")
  assert got.stdout.strip() == "alice"
  assert payload.read_text() == "precious"


def test_load_by_path_adds_nothing_to_a_repo(kelso_env):
  app_id = "ports-demo"
  elsewhere = kelso_env.root / "checkout" / f"{app_id}.klso"
  elsewhere.parent.mkdir()
  (kelso_env.local_repo / f"{app_id}.klso").rename(elsewhere)

  loaded = kelso_env.run("load", str(elsewhere))
  assert loaded.returncode == 0, loaded.stderr

  assert not (kelso_env.local_repo / f"{app_id}.klso").exists()
  assert (kelso_env.run_root / app_id / "app_bundle" / "manifest.toml").is_file()


def test_load_by_path_refuses_to_take_over_another_bundles_id(kelso_env):
  app_id = "ports-demo"
  other = kelso_env.root / "checkout" / f"{app_id}.klso"
  other.parent.mkdir()
  _write_bundle(
    kelso_env,
    "scratch",
    '[app]\nversion = "1"\nnetwork_mode = "open"\n\n[run.main]\nimage = "alpine"\n',
  )
  (kelso_env.local_repo / "scratch.klso").rename(other)

  assert kelso_env.run("load", app_id).returncode == 0

  refused = kelso_env.run("load", str(other))
  assert refused.returncode == 1
  assert "previously loaded from" in refused.stderr


def test_load_refuses_while_containers_are_running(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0

  ctx = KelsoCtx(load_config_file(kelso_env.config))
  app = ctx.resolve_app_id(app_id)
  with pytest.raises(ValueError, match=f"kelso stop {app_id}"):
    load(app, ctx.inventory.bundle(app).path, ctx)


def test_load_refuses_when_config_is_gone_but_data_remains(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  (kelso_env.volumes_root / "data" / BASIC / "config" / "db").write_text("rows")
  kelso_env.app_logtab(BASIC).unlink()

  refused = kelso_env.run("load", f"{BASIC}@local")
  assert refused.returncode == 1
  assert "volume data but no config" in refused.stderr
  assert f"kelso rm --purge {BASIC}" in refused.stderr


def test_reloading_after_a_deleted_run_dir_reuses_config(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  minted = kelso_env.run("secret", "reveal", BASIC, "admin_pass").stdout.strip()
  shutil.rmtree(kelso_env.run_root / BASIC)

  assert kelso_env.run("load", BASIC).returncode == 0
  again = kelso_env.run("secret", "reveal", BASIC, "admin_pass").stdout.strip()
  assert again == minted


def test_app_links_are_relative_and_managed_links_are_absolute(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  volumes = kelso_env.run_root / BASIC / "volumes"

  app_link = volumes / "app" / "bin"
  assert app_link.is_symlink()
  assert app_link.readlink() == Path("../../app_bundle/bin")
  assert (
    app_link.resolve() == (kelso_env.run_root / BASIC / "app_bundle" / "bin").resolve()
  )

  data_link = volumes / "data" / "config"
  assert data_link.is_symlink()
  assert data_link.readlink().is_absolute()
  assert data_link.readlink() == kelso_env.volumes_root / "data" / BASIC / "config"

  temp_link = volumes / "temp" / "cache"
  assert temp_link.readlink() == kelso_env.volumes_root / "temp" / BASIC / "cache"


def _link_volume_kind(kelso_env, kind: str, target: Path) -> None:
  root = kelso_env.volumes_root / kind
  if root.is_dir() and not root.is_symlink():
    root.rmdir()
  root.symlink_to(target)


def test_a_linked_volume_kind_puts_the_data_at_the_target(kelso_env):
  elsewhere = kelso_env.root.parent / "nas" / "data"
  elsewhere.mkdir(parents=True)
  _link_volume_kind(kelso_env, "data", elsewhere)

  assert kelso_env.run("load", BASIC).returncode == 0

  assert (elsewhere / BASIC / "config").is_dir()
  link = kelso_env.run_root / BASIC / "volumes" / "data" / "config"
  assert link.readlink() == kelso_env.volumes_root / "data" / BASIC / "config"


def test_a_dangling_volume_kind_link_blocks_load(kelso_env):
  missing = kelso_env.root.parent / "nas-not-mounted" / "data"
  _link_volume_kind(kelso_env, "data", missing)

  refused = kelso_env.run("load", BASIC)
  assert refused.returncode == 1
  assert f"links to {missing}, which does not exist" in refused.stderr
  assert not missing.exists()


BUILT = "built"
BUILT_MANIFEST = """\
[app]
version = "1"
network_mode = "open"

[run.main]
build = "web"
"""


def _write_built(kelso_env, kind: str, text: str = "one") -> Path:
  if kind == "md":
    bundle = kelso_env.local_repo / f"{BUILT}.klso.md"
    bundle.write_text(
      f'```toml klso_path="manifest.toml"\n{BUILT_MANIFEST}```\n\n'
      '```docker klso_path="web/Dockerfile"\nFROM alpine:3\n```\n\n'
      f'```text klso_path="web/app.txt"\n{text}\n```\n'
    )
    return bundle
  bundle = _write_bundle(kelso_env, BUILT, BUILT_MANIFEST)
  (bundle / "web").mkdir(exist_ok=True)
  (bundle / "web" / "Dockerfile").write_text("FROM alpine:3\n")
  (bundle / "web" / "app.txt").write_text(text)
  return bundle


def _load_built(kelso_env, kind: str, bundle: Path):
  if kind == "dev":
    kelso_env.config.write_text("dev_mode = true\n" + kelso_env.config.read_text())
    return kelso_env.run("load", "--dev", str(bundle))
  return kelso_env.run("load", str(bundle))


@pytest.mark.parametrize("kind", ["folder", "md", "dev"])
def test_a_built_unit_builds_from_its_bundle_and_a_dev_edit_rebuilds(kelso_env, kind):
  bundle = _write_built(kelso_env, kind)
  loaded = _load_built(kelso_env, kind, bundle)
  assert loaded.returncode == 0, loaded.stderr
  started = kelso_env.run("start", BUILT)
  assert "main, build=web" in started.stdout

  service = _compose(kelso_env, BUILT)["services"]["main"]
  context = str(bundle / "web") if kind == "dev" else "./app_bundle/web"
  assert service["build"] == {"context": context}
  assert service["pull_policy"] == "never"
  assert service["image"].startswith("kelso-built-main:")

  _write_built(kelso_env, kind, text="two")
  assert kelso_env.run("restart", BUILT).returncode == 0
  rebuilt = _compose(kelso_env, BUILT)["services"]["main"]["image"]
  assert (rebuilt != service["image"]) == (kind == "dev")


@pytest.mark.parametrize(
  "change",
  [
    lambda web: (web / "app.txt").write_text("two"),
    lambda web: (web / "app.txt").rename(web / "other.txt"),
    lambda web: (web / "app.txt").chmod(0o755),
    lambda web: (web / "empty").mkdir(),
    lambda web: (web / "link").unlink() or (web / "link").symlink_to("Dockerfile"),
  ],
)
def test_any_change_docker_would_see_changes_the_tag(tmp_path, change):
  web = tmp_path / "web"
  web.mkdir()
  (web / "Dockerfile").write_text("FROM alpine:3\n")
  (web / "app.txt").write_text("one")
  (web / "link").symlink_to("app.txt")
  before = build_tag("demo", "main", web)

  change(web)
  assert build_tag("demo", "main", web) != before


@pytest.mark.parametrize(
  ("kind", "breaks", "says"),
  [
    (
      kind,
      "no folder",
      "[run.main] build: {web} is not a folder. Add it, or fix build.",
    )
    for kind in ("folder", "dev")
  ]
  + [
    (kind, "no Dockerfile", "[run.main] build: {web} has no Dockerfile. Add one")
    for kind in ("folder", "dev")
  ]
  + [
    ("folder", breaks, "outside the bundle. Remove the link, or copy what it")
    for breaks in ("folder", "Dockerfile", "file in it", "linked folder")
  ]
  + [
    ("dev", breaks, "outside the bundle. Copy what it builds from into the bundle")
    for breaks in ("folder", "Dockerfile")
  ],
)
def test_a_build_folder_kelso_cannot_use_is_refused(kelso_env, kind, breaks, says):
  web = _write_built(kelso_env, kind) / "web"
  outside = kelso_env.root / "elsewhere"
  if breaks == "no folder":
    shutil.rmtree(web)
  elif breaks == "no Dockerfile":
    (web / "Dockerfile").unlink()
  elif breaks == "file in it":
    outside.write_text("host secret")
    (web / "leak").symlink_to(outside)
  elif breaks == "linked folder":
    outside.write_text("host secret")
    (web.parent / "shared").mkdir()
    (web.parent / "shared" / "leak").symlink_to(outside)
    (web / "lib").symlink_to("../shared")
  else:
    moved = web if breaks == "folder" else web / "Dockerfile"
    moved.rename(outside)
    moved.symlink_to(outside)

  refused = _load_built(kelso_env, kind, web.parent)
  assert refused.returncode == 1
  assert says.format(web=web) in refused.stderr
  assert not (kelso_env.run_root / BUILT).exists()


# docker build copies a link as a link, so only a copy kelso makes can leak.
@pytest.mark.parametrize("link", [".venv/bin/python", "web/leak", "web/lib"])
def test_a_dev_bundle_may_link_out(kelso_env, link):
  bundle = _write_built(kelso_env, "dev")
  outside = kelso_env.root / "elsewhere"
  outside.mkdir()
  (outside / "leak").write_text("host secret")
  (bundle / link).parent.mkdir(parents=True, exist_ok=True)
  (bundle / link).symlink_to(outside if link == "web/lib" else outside / "leak")
  loaded = _load_built(kelso_env, "dev", bundle)
  assert loaded.returncode == 0, loaded.stderr


@pytest.mark.parametrize(
  ("text", "blanked"),
  [
    ("$HOME", {"HOME"}),
    ("${HOME}", {"HOME"}),
    ("${HOME:-x}", {"HOME"}),
    ("$$HOME", set()),
    ("$$${HOME}", {"HOME"}),
    ("$$$HOME", {"HOME"}),
    ("$$$$HOME", set()),
    ("a $X and ${Y}", {"X", "Y"}),
  ],
)
def test_compose_variables_are_blanked_but_literal_dollars_are_not(
  tmp_path, text, blanked
):
  (tmp_path / "compose.yml").write_text(f"x: {text}\n")
  assert blank_env(tmp_path) == dict.fromkeys(blanked, "")


def test_pull_policy_on_a_build_unit_is_refused(kelso_env):
  bad_manifest = """
[app]
version = "1.0.0"
network_mode = "open"

[run.main]
build = "web"
compose = { pull_policy = "always" }
"""
  bad_bundle = _write_bundle(kelso_env, "badpull", bad_manifest)
  (bad_bundle / "web").mkdir()
  (bad_bundle / "web" / "Dockerfile").write_text("FROM alpine:3\n")
  refused = kelso_env.run("load", str(bad_bundle))
  assert refused.returncode == 1
  assert "pull_policy" in refused.stderr


def test_klso_md_missing_dockerfile_does_not_overwrite_loaded_app(kelso_env):
  bundle = kelso_env.root / "mdbuild.klso.md"
  good = (
    '```toml klso_path="manifest.toml"\n'
    '[app]\nversion = "1.0.0"\nnetwork_mode = "open"\n'
    '[run.main]\nbuild = "web"\n```\n'
    '```docker klso_path="web/Dockerfile"\nFROM alpine:3\n```\n'
  )
  bundle.write_text(good)
  assert kelso_env.run("load", str(bundle)).returncode == 0
  before = (
    kelso_env.root / "var" / "run" / "mdbuild" / "app_bundle" / "web" / "Dockerfile"
  ).read_text()

  broken = (
    '```toml klso_path="manifest.toml"\n'
    '[app]\nversion = "1.0.0"\nnetwork_mode = "open"\n'
    '[run.main]\nbuild = "web"\n```\n'
    '```txt klso_path="web/note.txt"\nhello\n```\n'
  )
  bundle.write_text(broken)
  failed = kelso_env.run("load", str(bundle))
  assert failed.returncode == 1
  assert "has no Dockerfile" in failed.stderr
  after = (
    kelso_env.root / "var" / "run" / "mdbuild" / "app_bundle" / "web" / "Dockerfile"
  ).read_text()
  assert after == before


def test_app_volumes_are_mounted_read_only(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  mounts = _compose(kelso_env, BASIC)["services"]["main"]["volumes"]

  by_target = {mount["target"]: mount for mount in mounts}
  assert by_target["/myapp/bin"]["source"] == "./volumes/app/bin"
  assert by_target["/myapp/bin"]["read_only"] is True
  assert by_target["/myapp/config"]["source"] == "./volumes/data/config"
  assert "read_only" not in by_target["/myapp/config"]
  assert by_target["/myapp/cache"]["source"] == "./volumes/temp/cache"
  # A missing source is docker's to refuse, not to create.
  assert all(m["bind"] == {"create_host_path": False} for m in mounts)


def test_readonly_false_on_an_app_volume_is_a_manifest_error(kelso_env):
  _write_bundle(
    kelso_env,
    "bad-app-volume",
    _volumes_manifest('assets = { kind = "app", readonly = false }'),
  )

  refused = kelso_env.run("load", "bad-app-volume")
  assert refused.returncode == 1
  assert "app volumes are always mounted read-only" in refused.stderr
  assert "assets" in refused.stderr
  assert not (kelso_env.run_root / "bad-app-volume").exists()


@pytest.mark.parametrize("action", ["load", "reload", "update", LoadJob, UpdateJob])
def test_a_dropped_volume_keeps_its_data_and_is_reported(kelso_env, action):
  app_id = "vol-churn"
  _write_bundle(
    kelso_env,
    app_id,
    _volumes_manifest('one = { kind = "data" }\ntwo = { kind = "data" }'),
  )
  assert kelso_env.run("load", app_id).returncode == 0
  payload = kelso_env.volumes_root / "data" / app_id / "two" / "keep.txt"
  payload.write_text("still here")

  _write_bundle(kelso_env, app_id, _volumes_manifest('one = { kind = "data" }'))
  if isinstance(action, str):
    done = kelso_env.run(action, app_id)
    assert done.returncode == 0, done.stderr
    report = done.stderr
  else:
    ctx = KelsoCtx(load_config_file(kelso_env.config))
    job = action.call({"app": app_id}, ctx, started_by="test")
    assert job.state == DONE, job.error
    report = (ctx.config.activity_root / job.log).read_text()

  assert not (kelso_env.run_root / app_id / "volumes" / "data" / "two").exists()
  assert payload.read_text() == "still here"
  assert report.count(f"{app_id}: Volume two is no longer declared") == 1
  assert "declare two as a data volume again" in report


@pytest.mark.parametrize("kind", ["data", "bulk", "temp", "logs", "host", "app"])
def test_removed_volume_warnings_depend_on_who_owns_the_files(kelso_env, kind):
  app = "vol-churn"
  bundle = _write_bundle(
    kelso_env, app, _volumes_manifest(f'old = {{ kind = "{kind}" }}')
  )
  if kind == "app":
    (bundle / "old").mkdir()
  if kind == "host":
    (kelso_env.root / "external-data").mkdir()
    assert kelso_env.run("config", app, "volume.old=media").returncode == 0
  started = kelso_env.run("start", app)
  assert started.returncode == 0, started.stderr
  _write_bundle(kelso_env, app, _volumes_manifest(""))
  done = kelso_env.run("reload", app)
  assert done.returncode == 0, done.stderr
  if kind == "app":
    assert "Volume old" not in done.stderr
  elif kind == "host":
    assert "host directory was left untouched" in done.stderr
  elif kind in ("temp", "logs"):
    assert "remain until cleanup" in done.stderr
  else:
    assert f"declare old as a {kind} volume again" in done.stderr


def test_an_added_volume_is_created_empty(kelso_env):
  app_id = "vol-churn"
  _write_bundle(kelso_env, app_id, _volumes_manifest('one = { kind = "data" }'))
  assert kelso_env.run("load", app_id).returncode == 0

  _write_bundle(
    kelso_env,
    app_id,
    _volumes_manifest('one = { kind = "data" }\ntwo = { kind = "data" }'),
  )
  assert kelso_env.run("load", app_id).returncode == 0

  added = kelso_env.volumes_root / "data" / app_id / "two"
  assert added.is_dir()
  assert list(added.iterdir()) == []


def test_a_new_volume_is_writable_by_any_user(kelso_env):
  app_id = "vol-mode"
  _write_bundle(kelso_env, app_id, _volumes_manifest('one = { kind = "data" }'))
  assert kelso_env.run("load", app_id).returncode == 0

  made = kelso_env.volumes_root / "data" / app_id / "one"
  assert made.stat().st_mode & 0o7777 == 0o1777


def test_a_mount_inside_another_volume_is_created_by_kelso(kelso_env):
  app_id = "vol-nested"
  manifest = _volumes_manifest(
    'config = { kind = "data" }\ntrickplay = { kind = "temp" }'
  ).replace(
    "volumes = { }",
    'volumes = { config = "/config", trickplay = "/config/data/trickplay" }',
  )
  _write_bundle(kelso_env, app_id, manifest)
  assert kelso_env.run("load", app_id).returncode == 0

  config = kelso_env.volumes_root / "data" / app_id / "config"
  assert (config / "data" / "trickplay").is_dir()
  assert (config / "data").stat().st_mode & 0o7777 == 0o1777


def test_changing_a_volumes_kind_is_refused(kelso_env):
  app_id = "vol-churn"
  _write_bundle(kelso_env, app_id, _volumes_manifest('one = { kind = "data" }'))
  assert kelso_env.run("load", app_id).returncode == 0

  _write_bundle(kelso_env, app_id, _volumes_manifest('one = { kind = "bulk" }'))
  refused = kelso_env.run("load", app_id)
  assert refused.returncode == 1
  assert "changed kind from data to bulk" in refused.stderr
  assert (kelso_env.run_root / app_id / "volumes" / "data" / "one").is_symlink()


def test_config_round_trips_through_config_dir(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0

  logtab = kelso_env.app_logtab(BASIC).read_text()
  assert "config/admin_user" in logtab
  assert "meta/origin" in logtab
  assert "meta/loaded_at" in logtab
  assert 'meta/loaded_version\t"0.1.0"' in logtab
  activity = (kelso_env.root / "var" / "activity.logtab").read_text()
  assert f'apps/{BASIC}/status\t{{"verb":"loaded","version":"0.1.0"}}' in activity

  assert BASIC not in kelso_env.read_db().get("apps", {})


def test_an_unloaded_app_can_be_configured_then_started(kelso_env):
  refused = kelso_env.run("start", BASIC)
  assert refused.returncode == 1
  assert f"kelso config {BASIC} admin_user=<value>" in refused.stderr

  started = kelso_env.start(BASIC, "admin_user=alice")
  assert started.returncode == 0, started.stderr

  got = kelso_env.run("config", BASIC, "admin_user")
  assert got.stdout.strip() == "alice"


def test_reloading_does_not_regenerate_an_existing_auto_secret(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  first = kelso_env.run("secret", "reveal", BASIC, "admin_pass").stdout.strip()
  assert first

  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("load", BASIC).returncode == 0

  again = kelso_env.run("secret", "reveal", BASIC, "admin_pass").stdout.strip()
  assert again == first


def _respelled(path: Path) -> Path:
  other = path.parent.parent / path.parent.name.swapcase() / path.name
  if not other.exists():
    pytest.skip("filesystem is case-sensitive")
  return other


def test_load_accepts_its_own_bundle_spelled_in_another_case(kelso_env):
  source = kelso_env.local_repo / f"{BASIC}.klso"
  assert kelso_env.run("load", str(_respelled(source))).returncode == 0

  again = kelso_env.run("load", str(source))
  assert again.returncode == 0, again.stderr


def test_rm_removes_the_run_dir_volumes_and_routes(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0
  assert kelso_env.read_db()["routes"][app_id]

  kelso_env.run("stop", app_id)
  removed = kelso_env.run("rm", "--purge", app_id, "-y")
  assert removed.returncode == 0, removed.stderr

  assert not (kelso_env.run_root / app_id).exists()
  assert not kelso_env.app_logtab(app_id).exists()
  for kind in ("data", "temp", "bulk", "logs"):
    assert not (kelso_env.volumes_root / kind / app_id).exists()
  assert app_id not in kelso_env.read_db().get("routes", {})
  # The catalog entry is the reload path, so it survives on purpose.
  assert (kelso_env.local_repo / f"{app_id}.klso").is_dir()


def test_load_shows_docker_the_folders_it_will_bind(kelso_env, monkeypatch):
  monkeypatch.setattr("kelso.lib.config.docker_in_vm", lambda: True)

  assert kelso_env.run("load", BASIC).returncode == 0

  run_root = kelso_env.run_root.resolve()
  calls = [json.loads(line) for line in kelso_env.docker_log.read_text().splitlines()]
  assert [c["args"] for c in calls if "stat" in c["args"]] == [
    [
      "run",
      "--rm",
      "-v",
      f"{run_root}:{run_root}:ro",
      "alpine:3.22",
      "stat",
      "--",
      str(run_root / BASIC / "app_bundle" / "bin"),
    ]
  ]


def test_rm_needs_confirmation_and_says_it_cannot_be_undone(kelso_env):
  app_id = "ports-demo"
  assert kelso_env.run("start", app_id).returncode == 0

  kelso_env.run("stop", app_id)
  declined = kelso_env.run("rm", app_id, input="n\n", tty=True)
  assert declined.returncode == 0, declined.stderr
  assert "back it up first" in declined.stdout
  assert "Nothing removed" in declined.stdout
  assert (kelso_env.run_root / app_id).is_dir()

  kelso_env.run("stop", app_id)
  confirmed = kelso_env.run("rm", "--purge", app_id, "-y")
  assert confirmed.returncode == 0, confirmed.stderr
  assert not (kelso_env.run_root / app_id).exists()
  assert not kelso_env.app_logtab(app_id).exists()


def test_rm_reports_host_volumes_it_leaves_alone(kelso_env):
  app_id = "host-volumes"
  host_path = kelso_env.root / "external-data"
  host_path.mkdir()
  assert kelso_env.start(app_id, "volume.hostvol1=media").returncode == 0

  kelso_env.run("stop", app_id)
  removed = kelso_env.run("rm", "--purge", app_id, input="y\n", tty=True)
  assert removed.returncode == 0, removed.stderr
  assert str(host_path) in removed.stdout
  assert host_path.is_dir()


def test_rm_then_start_is_a_clean_reload(kelso_env):
  assert kelso_env.start(BASIC, "admin_user=alice").returncode == 0
  minted = kelso_env.run("secret", "reveal", BASIC, "admin_pass").stdout.strip()

  kelso_env.run("stop", BASIC)
  assert kelso_env.run("rm", "--purge", BASIC, "-y").returncode == 0

  restarted = kelso_env.start(BASIC, "admin_user=bob")
  assert restarted.returncode == 0, restarted.stderr
  assert (kelso_env.run_root / BASIC / "app_bundle" / "manifest.toml").is_file()

  fresh = kelso_env.run("secret", "reveal", BASIC, "admin_pass").stdout.strip()
  assert fresh and fresh != minted
