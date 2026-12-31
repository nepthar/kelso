import json

import pytest
import yaml

from kelso.lib import backup as backup_lib
from kelso.lib import image_check
from kelso.lib.apps import AppID
from kelso.lib.config import load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.lib.resolved_images import (
  canonical_repo,
  split_image_ref,
  validate_resolved_images,
)
from kelso.operations import load as load_ops
from kelso.operations.load import load
from kelso.operations.recover import purge, recover
from kelso.operations.run import reload_app

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64
ID_A = "sha256:" + "1" * 64
ID_B = "sha256:" + "2" * 64
ID_C = "sha256:" + "3" * 64

IMG = "localhost:5000/demo:latest"
REPO = "localhost:5000/demo"


def _ctx(kelso_env) -> KelsoCtx:
  return KelsoCtx(load_config_file(kelso_env.config))


def _write_bundle(kelso_env, name: str, manifest: str):
  bundle = kelso_env.local_repo / f"{name}.klso"
  bundle.mkdir(exist_ok=True)
  path = bundle / "manifest.toml"
  path.write_text(manifest)
  return bundle


def _compose(kelso_env, app: str) -> dict:
  return yaml.safe_load((kelso_env.run_root / app / "compose.yml").read_text())


def _docker_calls(kelso_env) -> list[list[str]]:
  return [
    json.loads(line)["args"] for line in kelso_env.docker_log.read_text().splitlines()
  ]


def _containers(kelso_env) -> list[dict]:
  return (
    json.loads(kelso_env.docker_state.read_text())
    if kelso_env.docker_state.exists()
    else []
  )


def _registry(
  tag_digest: str,
  tag_id: str,
  *,
  digests: dict[str, dict[str, str]] | None = None,
  offline: bool = False,
  extra_tags: dict[str, dict[str, str]] | None = None,
) -> dict:
  all_digests = {
    f"{REPO}@{DIGEST_A}": {"id": ID_A},
    f"{REPO}@{DIGEST_B}": {"id": ID_B},
  }
  if digests is not None:
    all_digests = digests
  return {
    "offline": offline,
    "tags": {IMG: {"digest": tag_digest, "id": tag_id}, **(extra_tags or {})},
    "digests": all_digests,
  }


def _demo_manifest(image: str = IMG, *, version: str = "1.0", extra: str = "") -> str:
  return f"""\
[app]
version = "{version}"
network_mode = "open"

[volumes]
db = {{ kind = "data" }}

[run.main]
image = "{image}"
volumes = {{ db = "/db" }}
{extra}
"""


@pytest.mark.parametrize(
  "ref, repo, tag, digest, canonical",
  [
    ("alpine", "alpine", None, None, "docker.io/library/alpine"),
    ("alpine:3.20", "alpine", "3.20", None, "docker.io/library/alpine"),
    (
      "docker.io/alpine:latest",
      "docker.io/alpine",
      "latest",
      None,
      "docker.io/library/alpine",
    ),
    (
      "index.docker.io/library/alpine:latest",
      "index.docker.io/library/alpine",
      "latest",
      None,
      "docker.io/library/alpine",
    ),
    ("user/app:1", "user/app", "1", None, "docker.io/user/app"),
    ("localhost:5000/app", "localhost:5000/app", None, None, "localhost:5000/app"),
    ("localhost:5000/app:v1", "localhost:5000/app", "v1", None, "localhost:5000/app"),
    (
      f"ghcr.io/immich-app/immich-server:v1.120@{DIGEST_A}",
      "ghcr.io/immich-app/immich-server",
      "v1.120",
      DIGEST_A,
      "ghcr.io/immich-app/immich-server",
    ),
  ],
)
def test_image_ref_parsing_and_canonicalization(ref, repo, tag, digest, canonical):
  got_repo, got_tag, got_digest = split_image_ref(ref)
  assert (got_repo, got_tag, got_digest) == (repo, tag, digest)
  assert canonical_repo(got_repo) == canonical


@pytest.mark.parametrize(
  "entry",
  [
    f"{REPO}@sha256:short",
    f"{REPO}:latest",
    ID_A,
    "",
  ],
)
def test_invalid_resolved_images_are_rejected(entry):
  from pathlib import Path

  from kelso.lib.spec import AppSpec

  spec = AppSpec.from_bytes(_demo_manifest().encode(), AppID("bad-ref"), Path("m.toml"))
  with pytest.raises(ValueError):
    validate_resolved_images({"main": entry}, spec)


def test_end_to_end_mutable_tag_update_restore_eviction_and_offline_restart(kelso_env):
  _write_bundle(kelso_env, "app1", _demo_manifest())
  _write_bundle(kelso_env, "app2", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))

  # Load resolves and pulls build A, saves it, and writes the digest into compose.yml.
  assert kelso_env.run("load", "app1").returncode == 0
  assert ["pull", f"{IMG}@{DIGEST_A}"] in _docker_calls(kelso_env)
  assert _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{IMG}@{DIGEST_A}"

  # Start uses the already-resolved image without pulling again.
  before_start = len(_docker_calls(kelso_env))
  assert kelso_env.run("start", "app1").returncode == 0
  assert not any(
    c[:1] in (["pull"], ["buildx"]) for c in _docker_calls(kelso_env)[before_start:]
  )
  assert kelso_env.run("start", "app2").returncode == 0
  assert _compose(kelso_env, "app2")["services"]["main"]["image"] == f"{IMG}@{DIGEST_A}"
  assert {c["app_id"]: c["image_id"] for c in _containers(kelso_env)} == {
    "app1": ID_A,
    "app2": ID_A,
  }

  # Save marker data on app1 while running build A.
  db1 = kelso_env.volumes_root / "data" / "app1" / "db" / "marker.txt"
  db1.write_text("from-A")

  # Move the mutable tag to build B in the registry (both A and B stay available).
  kelso_env.set_registry(_registry(DIGEST_B, ID_B))

  # image_check queries the tag once and flags both apps.
  before = len(_docker_calls(kelso_env))
  newer = image_check.check_images(_ctx(kelso_env))
  assert newer == {"app1": [IMG], "app2": [IMG]}
  inspect_calls = [
    c
    for c in _docker_calls(kelso_env)[before:]
    if c[:3] == ["buildx", "imagetools", "inspect"]
  ]
  assert len(inspect_calls) == 1

  # Update only app1 (same-tag update). Update backup must hold A's resolved image.
  updated = kelso_env.run("update", "app1")
  assert updated.returncode == 0, updated.stderr
  assert "newer image build(s)" in updated.stdout
  assert f"{DIGEST_A[:19]}… → {DIGEST_B[:19]}…" in updated.stdout
  assert _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{IMG}@{DIGEST_B}"
  assert (
    next(c for c in _containers(kelso_env) if c["app_id"] == "app1")["image_id"] == ID_B
  )

  # Now image_check flags only app2.
  assert image_check.check_images(_ctx(kelso_env)) == {"app2": [IMG]}

  # Take registry offline: app2 still restarts on cached build A with zero registry calls.
  kelso_env.set_registry(_registry(DIGEST_B, ID_B, offline=True))
  before = len(_docker_calls(kelso_env))
  assert kelso_env.run("restart", "app2").returncode == 0
  assert _compose(kelso_env, "app2")["services"]["main"]["image"] == f"{IMG}@{DIGEST_A}"
  assert (
    next(c for c in _containers(kelso_env) if c["app_id"] == "app2")["image_id"] == ID_A
  )
  assert not any(
    c[:1] in (["pull"], ["buildx"]) for c in _docker_calls(kelso_env)[before:]
  )

  # Restore registry online, write B data on app1, take backup B, then restore update backup (A).
  kelso_env.set_registry(_registry(DIGEST_B, ID_B))
  db1.write_text("from-B")
  taken_b = kelso_env.run("backup", "run", "app1")
  assert taken_b.returncode == 0, taken_b.stderr
  backup_b = taken_b.stdout.split("Backup ")[1].split()[0]
  [backup_a] = [
    b.id
    for b in backup_lib.backups(backup_lib.repository(_ctx(kelso_env)), "app1")
    if b.reason == "update"
  ]

  assert kelso_env.run("stop", "app1").returncode == 0
  # Preview shows digest change separately from manifest changes.
  preview_out = kelso_env.run("restore", "app1", backup_a, input="n\n", tty=True).stdout
  assert "Image digests" in preview_out
  assert f"{DIGEST_B[:19]}… → {DIGEST_A[:19]}…" in preview_out

  # Restore A while cached, start, and restart: verify digest, image ID, and data.
  assert kelso_env.run("restore", "app1", backup_a, "-y").returncode == 0
  assert _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{IMG}@{DIGEST_A}"
  assert db1.read_text() == "from-A"
  assert kelso_env.run("start", "app1").returncode == 0
  assert (
    next(c for c in _containers(kelso_env) if c["app_id"] == "app1")["image_id"] == ID_A
  )
  assert kelso_env.run("restart", "app1").returncode == 0
  assert (
    next(c for c in _containers(kelso_env) if c["app_id"] == "app1")["image_id"] == ID_A
  )

  # Evict A from local cache, restore B, then restore A to prove pull-by-digest.
  assert kelso_env.run("stop", "app1").returncode == 0
  assert kelso_env.run("restore", "app1", backup_b, "-y").returncode == 0
  assert db1.read_text() == "from-B"
  images = json.loads(kelso_env.docker_state.with_name("docker-images").read_text())
  kelso_env.set_images([i for i in images if i["ID"] != ID_A])

  before = len(_docker_calls(kelso_env))
  assert kelso_env.run("restore", "app1", backup_a, "-y").returncode == 0
  assert ["pull", f"{IMG}@{DIGEST_A}"] in _docker_calls(kelso_env)[before:]
  assert _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{IMG}@{DIGEST_A}"
  assert db1.read_text() == "from-A"

  # Failed digest fetch on restore must refuse BEFORE any state change.
  assert kelso_env.run("restore", "app1", backup_b, "-y").returncode == 0
  images = json.loads(kelso_env.docker_state.with_name("docker-images").read_text())
  kelso_env.set_images([i for i in images if i["ID"] != ID_A])
  kelso_env.set_registry(
    _registry(DIGEST_B, ID_B, digests={f"{REPO}@{DIGEST_B}": {"id": ID_B}})
  )

  failed = kelso_env.run("restore", "app1", backup_a, "-y")
  assert failed.returncode == 1
  assert "main" in failed.stderr and DIGEST_A in failed.stderr
  assert "Nothing was changed" in failed.stderr
  assert db1.read_text() == "from-B"
  assert _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{IMG}@{DIGEST_B}"


def test_multi_unit_startup_job_explicit_digest_and_compose_run(kelso_env):
  immich = f"ghcr.io/immich-app/immich-server:v1.120@{DIGEST_C}"
  manifest = f"""\
[app]
version = "1.0"
network_mode = "open"

[run.migrate]
image = "{IMG}"
startup_await = true

[run.main]
image = "{immich}"

[commands.check]
run_unit = "migrate"
cmd = "true"
"""
  _write_bundle(kelso_env, "multi", manifest)
  kelso_env.set_registry(
    _registry(
      DIGEST_A,
      ID_A,
      digests={
        f"{REPO}@{DIGEST_A}": {"id": ID_A},
        f"ghcr.io/immich-app/immich-server@{DIGEST_C}": {"id": ID_C},
      },
    )
  )

  # Load resolves and pulls every unit atomically (including startup_await and explicit digests).
  assert kelso_env.run("load", "multi").returncode == 0
  compose = _compose(kelso_env, "multi")
  assert compose["services"]["main"]["image"] == immich
  assert compose["services"]["migrate"]["image"] == f"{IMG}@{DIGEST_A}"

  # Running a command on the stopped app uses the already-resolved image without pulling.
  before = len(_docker_calls(kelso_env))
  assert kelso_env.run("cmd", "multi", "check").returncode == 0
  assert not any(
    c[:1] in (["pull"], ["buildx"]) for c in _docker_calls(kelso_env)[before:]
  )

  # Explicit manifest digests are skipped during image_check.
  assert image_check.check_images(_ctx(kelso_env)) == {}


def test_load_pull_failure_is_atomic(kelso_env):
  _write_bundle(kelso_env, "fail-load", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_A, ID_A, offline=True))

  failed = kelso_env.run("load", "fail-load")
  assert failed.returncode == 1
  assert not _ctx(kelso_env).is_loaded("fail-load")
  assert _ctx(kelso_env).existing_app_store("fail-load") is None


def test_pull_policy_never_skips_pulling_resolving_and_image_check(kelso_env):
  manifest = _demo_manifest(extra='[run.main.compose]\npull_policy = "never"\n')
  _write_bundle(kelso_env, "never-app", manifest)
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  kelso_env.set_images(
    [
      {
        "ID": "local123",
        "Repository": "localhost:5000/demo",
        "Tag": "latest",
        "Size": "5MB",
      }
    ]
  )

  assert kelso_env.run("start", "never-app").returncode == 0
  assert not any(c[:1] == ["pull"] for c in _docker_calls(kelso_env))
  assert _ctx(kelso_env).app_store("never-app").list_resolved_images() == {}
  assert _compose(kelso_env, "never-app")["services"]["main"]["image"] == IMG

  assert kelso_env.run("update", "never-app", "--no-backup").returncode == 0
  assert not any(c[:1] == ["pull"] for c in _docker_calls(kelso_env))
  assert "never-app" not in image_check.check_images(_ctx(kelso_env))


def test_update_failures_before_and_after_switch_and_candidate_validation(
  kelso_env, monkeypatch
):
  bundle = _write_bundle(kelso_env, "upd", _demo_manifest(version="1.0"))
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("start", "upd").returncode == 0
  assert _compose(kelso_env, "upd")["services"]["main"]["image"] == f"{IMG}@{DIGEST_A}"

  # Candidate resolved image for a different image is rejected before commit; old ones stay intact.
  assert kelso_env.run("stop", "upd").returncode == 0
  bad_resolved = {"main": f"other:latest@{DIGEST_B}"}
  with pytest.raises(ValueError, match="does not match manifest image"):
    load(AppID("upd"), bundle, _ctx(kelso_env), resolved_images=bad_resolved)
  assert _ctx(kelso_env).app_store("upd").list_resolved_images() == {
    "main": f"{IMG}@{DIGEST_A}"
  }

  # Failure before switch (offline registry pull failure) retains old resolved images.
  assert kelso_env.run("start", "upd").returncode == 0
  kelso_env.set_registry(_registry(DIGEST_B, ID_B, offline=True))
  failed_pull = kelso_env.run("update", "upd")
  assert failed_pull.returncode == 1
  assert _ctx(kelso_env).app_store("upd").list_resolved_images() == {
    "main": f"{IMG}@{DIGEST_A}"
  }

  # Failure after switch (materialize explodes) leaves update backup holding A; restore brings A back.
  kelso_env.set_registry(_registry(DIGEST_B, ID_B))
  _write_bundle(kelso_env, "upd", _demo_manifest(version="2.0"))
  with monkeypatch.context() as patch:
    patch.setattr(
      load_ops,
      "materialize",
      lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    failed_after = kelso_env.run("update", "upd")
  assert failed_after.returncode == 1
  [upd_backup] = [
    b.id
    for b in backup_lib.backups(backup_lib.repository(_ctx(kelso_env)), "upd")
    if b.reason == "update"
  ]
  assert kelso_env.run("restore", "upd", upd_backup, "-y").returncode == 0
  assert _compose(kelso_env, "upd")["services"]["main"]["image"] == f"{IMG}@{DIGEST_A}"


def test_cleanup_preserves_untagged_resolved_image(kelso_env):
  _write_bundle(kelso_env, "resolved-app", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("start", "resolved-app").returncode == 0
  assert kelso_env.run("stop", "resolved-app").returncode == 0

  # Simulate tag moving to B so A is untagged (<none>), plus an unrelated dangling image.
  kelso_env.set_images(
    [
      {
        "ID": ID_A,
        "Repository": REPO,
        "Tag": "<none>",
        "Digest": DIGEST_A,
        "RepoDigests": [f"{REPO}@{DIGEST_A}"],
        "Size": "10MB",
      },
      {
        "ID": "sha256:" + "9" * 64,
        "Repository": "<none>",
        "Tag": "<none>",
        "Digest": "<none>",
        "Size": "5MB",
      },
    ]
  )
  shown = kelso_env.run("cleanup").stdout
  assert ID_A not in shown
  assert "9" * 12 in shown


def test_whole_host_recovery_restores_and_pulls_resolved_digests(kelso_env):
  _write_bundle(kelso_env, "rec", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("start", "rec").returncode == 0
  assert kelso_env.run("backup", "run").returncode == 0

  # Purge the host and evict image A locally; tag moves to B.
  ctx = _ctx(kelso_env)
  purge(ctx)
  kelso_env.set_images([])
  kelso_env.set_registry(_registry(DIGEST_B, ID_B))

  result = recover(_ctx(kelso_env), kelso_env.root / "backups")
  assert "rec" in result.restored
  assert not result.failed
  assert _compose(kelso_env, "rec")["services"]["main"]["image"] == f"{IMG}@{DIGEST_A}"
  resolved = _ctx(kelso_env).app_store("rec").list_resolved_images()
  assert resolved == {"main": f"{IMG}@{DIGEST_A}"}


def test_reload_drops_removed_units_and_never_copies_bundle_resolved_images(kelso_env):
  manifest_two = f"""\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "{IMG}"

[run.worker]
image = "{IMG}"
"""
  bundle = _write_bundle(kelso_env, "shrink", manifest_two)
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("start", "shrink").returncode == 0
  assert set(_ctx(kelso_env).app_store("shrink").list_resolved_images()) == {
    "main",
    "worker",
  }

  # Drop worker and drop a rogue file into the bundle; reload removes worker
  # and reuses main's cached resolved image offline without trusting any bundle file.
  (bundle / "resolved_images.json").write_text(
    json.dumps({"main": f"{IMG}@{DIGEST_B}"})
  )
  (bundle / "manifest.toml").write_text(_demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_B, ID_B, offline=True))
  assert kelso_env.run("reload", "shrink").returncode == 0
  resolved = _ctx(kelso_env).app_store("shrink").list_resolved_images()
  assert resolved == {"main": f"{IMG}@{DIGEST_A}"}


def test_restore_verifies_explicit_manifest_digests_without_saved_metadata(kelso_env):
  explicit_img = f"{REPO}:v1@{DIGEST_A}"
  _write_bundle(kelso_env, "exp-app", _demo_manifest(image=explicit_img))
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("load", "exp-app").returncode == 0
  # Clear saved resolved images to simulate a backup made without them.
  with _ctx(kelso_env).app_lock("exp-app", "test") as store:
    store.set_resolved_images({})
  db = kelso_env.volumes_root / "data" / "exp-app" / "db" / "data.txt"
  db.write_text("old")
  taken = kelso_env.run("backup", "run", "exp-app")
  assert taken.returncode == 0, taken.stderr
  backup_id = taken.stdout.split("Backup ")[1].split()[0]

  # Evict the explicit digest and go offline; restore must refuse before touching data.
  db.write_text("current")
  kelso_env.set_images([])
  kelso_env.set_registry(_registry(DIGEST_A, ID_A, offline=True))
  refused = kelso_env.run("restore", "exp-app", backup_id, "-y")
  assert refused.returncode == 1
  assert "main" in refused.stderr and DIGEST_A in refused.stderr
  assert db.read_text() == "current"


@pytest.mark.parametrize("manifest", ["[bad", _demo_manifest(image=f"{REPO}:v2")])
def test_reload_failure_keeps_running_app_and_load_holds_only_app_lock(
  kelso_env, monkeypatch, manifest
):
  import kelso.lib.resolved_images as ri

  bundle = _write_bundle(kelso_env, "lock-app", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))

  # Verify load holds app_lock but NOT global kelso_lock while pulling over the network.
  lock_states: list[tuple[bool, bool]] = []
  real_resolve = ri.resolve_images_for_load
  ctx = _ctx(kelso_env)

  def spy_resolve(*args, **kwargs):
    paths = (ctx.config.app_lockfile_path("lock-app"), ctx.config.kelso_lockfile_path)
    app_lock, host_lock = (ctx._locks.get(path) for path in paths)
    lock_states.append(
      (bool(app_lock and app_lock.is_locked), bool(host_lock and host_lock.is_locked))
    )
    return real_resolve(*args, **kwargs)

  monkeypatch.setattr(load_ops, "resolve_images_for_load", spy_resolve)
  load(AppID("lock-app"), bundle, ctx)
  assert lock_states == [(True, False)]

  assert kelso_env.run("start", "lock-app").returncode == 0
  assert len(_containers(kelso_env)) == 1

  (bundle / "manifest.toml").write_text(manifest)
  kelso_env.set_registry(_registry(DIGEST_B, ID_B, offline=True))
  with pytest.raises(
    (ValueError, RuntimeError), match="not valid TOML|registry unreachable"
  ):
    reload_app(AppID("lock-app"), bundle, ctx)
  assert len(_containers(kelso_env)) == 1
  assert _ctx(kelso_env).app_store("lock-app").list_resolved_images() == {
    "main": f"{IMG}@{DIGEST_A}"
  }


def test_incomplete_resolved_images_and_never_pull_explicit_digest(kelso_env):
  two_units = f"""\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "{IMG}"

[run.worker]
image = "{IMG}"
"""
  bundle = _write_bundle(kelso_env, "partial", two_units)
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  with pytest.raises(ValueError, match="Missing resolved image"):
    load(
      AppID("partial"),
      bundle,
      _ctx(kelso_env),
      resolved_images={"main": f"{IMG}@{DIGEST_A}"},
    )
  assert not _ctx(kelso_env).is_loaded("partial")

  # pull_policy = "never" with an explicit digest stays empty across load, update, and restore preview.
  explicit_never = _demo_manifest(
    image=f"{REPO}:v1@{DIGEST_A}",
    extra='[run.main.compose]\npull_policy = "never"\n',
  )
  _write_bundle(kelso_env, "never-exp", explicit_never)
  assert kelso_env.run("load", "never-exp").returncode == 0
  assert _ctx(kelso_env).app_store("never-exp").list_resolved_images() == {}
  taken = kelso_env.run("backup", "run", "never-exp")
  assert taken.returncode == 0, taken.stderr
  bid = taken.stdout.split("Backup ")[1].split()[0]

  updated = kelso_env.run("update", "never-exp", "--no-backup")
  assert updated.returncode == 0, updated.stderr
  assert _ctx(kelso_env).app_store("never-exp").list_resolved_images() == {}
  assert "newer image build" not in updated.stdout

  preview = kelso_env.run("restore", "never-exp", bid, input="n\n", tty=True).stdout
  assert "Image digests" not in preview


def test_cleanup_preserves_untagged_restic_and_reclaims_unused_tags_beside_digest(
  kelso_env,
):
  from kelso.lib.restic import RESTIC_IMAGE

  restic_repo, _, restic_digest = split_image_ref(RESTIC_IMAGE)
  kelso_env.set_images(
    [
      {
        "ID": "sha256:" + "7" * 64,
        "Repository": restic_repo,
        "Tag": "<none>",
        "Digest": restic_digest,
        "Size": "20MB",
      },
      {
        "ID": "sha256:" + "5" * 64,
        "Repository": "alpine",
        "Tag": "<none>",
        "Digest": DIGEST_A,
        "Size": "8MB",
      },
      {
        "ID": "sha256:" + "6" * 64,
        "Repository": "alpine",
        "Tag": "3.18",
        "Digest": DIGEST_B,
        "Size": "8MB",
      },
    ]
  )
  kelso_env.set_containers(
    [
      {
        "app_id": "",
        "run_unit": "",
        "id": "c-tagless",
        "state": "running",
        "image": f"alpine@{DIGEST_A}",
      }
    ]
  )
  shown = kelso_env.run("cleanup").stdout
  assert "7" * 12 not in shown
  assert "5" * 12 not in shown
  assert "alpine:3.18" in shown


@pytest.mark.parametrize("digest", [None, 42, "sha256:short"])
def test_registry_rejects_invalid_digest_json(monkeypatch, digest):
  import subprocess

  import kelso.lib.docker as docker

  result = subprocess.CompletedProcess([], 0, json.dumps(digest))
  monkeypatch.setattr(docker.subprocess, "run", lambda *a, **kw: result)
  with pytest.raises(ValueError, match="invalid digest"):
    docker.registry_digest(IMG)


def test_registry_digest_timeout_raises_docker_timeout(monkeypatch):
  import subprocess

  import kelso.lib.docker as docker_lib

  def slow(*args, **kwargs):
    raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

  monkeypatch.setattr(docker_lib.subprocess, "run", slow)
  with pytest.raises(docker_lib.DockerTimeout, match="still running"):
    docker_lib.registry_digest("alpine:latest")


def _wait_for_registry(port: int, timeout: float = 15.0) -> None:
  import time
  import urllib.request

  deadline = time.monotonic() + timeout
  url = f"http://127.0.0.1:{port}/v2/"
  while time.monotonic() < deadline:
    try:
      with urllib.request.urlopen(url, timeout=1) as resp:
        if resp.status == 200:
          return
    except Exception:
      time.sleep(0.2)
  raise TimeoutError(f"Registry at {url} did not become ready")


@pytest.mark.docker
def test_real_docker_controlled_registry_resolved_image_lifecycle(tmp_path):
  import os
  import re
  import shutil
  import socket
  import subprocess
  import sys
  import uuid

  from tests.conftest import write_test_seed

  if shutil.which("docker") is None:
    pytest.skip("docker is not installed")
  if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
    pytest.skip("docker daemon is not available")

  with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    reg_port = sock.getsockname()[1]

  reg_name = f"kelso-res-reg-{uuid.uuid4().hex[:8]}"
  repo = f"localhost:{reg_port}/demo"
  helper_repo = f"localhost:{reg_port}/helper"
  tag = f"{repo}:latest"
  helper_tag = f"{helper_repo}:v1"
  root = tmp_path / "kelso"
  (root / "conf" / "apps").mkdir(parents=True)
  (root / "volumes").mkdir()
  write_test_seed(root / "conf" / "master.key")
  (root / "config.toml").write_text('port_base = 43000\nroute_address = "127.0.0.1"\n')
  env = {**os.environ, "KELSO_ROOT": str(root)}

  def kelso(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
      [sys.executable, "-m", "kelso.cli", *args],
      env=env,
      capture_output=True,
      text=True,
    )

  def docker_out(*args: str) -> str:
    return subprocess.run(
      ["docker", *args], check=True, capture_output=True, text=True
    ).stdout.strip()

  def container_id(app: str, unit: str = "main") -> str:
    cid = docker_out(
      "ps",
      "-q",
      "--filter",
      f"label=kelso.app_id={app}",
      "--filter",
      f"label=kelso.run_unit={unit}",
    )
    assert cid, f"no running container for {app}/{unit}"
    return cid.splitlines()[0]

  def container_marker(app: str, unit: str = "main") -> str:
    return docker_out("exec", container_id(app, unit), "cat", "/marker")

  def container_img_id(app: str, unit: str = "main") -> str:
    return docker_out("inspect", "--format", "{{.Image}}", container_id(app, unit))

  def compose_image(app: str, unit: str = "main") -> str:
    data = yaml.safe_load((root / "var" / "run" / app / "compose.yml").read_text())
    return data["services"][unit]["image"]

  def write_app(name: str, body: str) -> None:
    d = root / "repos" / "local" / f"{name}.klso"
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.toml").write_text(body)

  def build_push(ref: str, marker: str) -> str:
    ctx_dir = tmp_path / f"img-{marker}"
    ctx_dir.mkdir(exist_ok=True)
    (ctx_dir / "Dockerfile").write_text(
      f'FROM alpine:3\nRUN printf "%s\\n" "{marker}" >/marker\n'
      f"""CMD ["sh", "-c", "trap 'exit 0' TERM INT; sleep 3600 & wait"]\n"""
    )
    subprocess.run(
      ["docker", "build", "-q", "-t", ref, str(ctx_dir)],
      check=True,
      capture_output=True,
    )
    pushed = subprocess.run(
      ["docker", "push", ref], check=True, capture_output=True, text=True
    )
    # Remove the local build tag so Kelso pulls from the registry like a real host.
    subprocess.run(["docker", "image", "rm", "-f", ref], capture_output=True)
    match = re.search(r"digest:\s*(sha256:[0-9a-f]{64})", pushed.stdout + pushed.stderr)
    assert match, f"missing digest in push output: {pushed.stdout}\n{pushed.stderr}"
    return match.group(1)

  created_refs: list[str] = [tag, helper_tag]
  try:
    subprocess.run(
      [
        "docker",
        "run",
        "-d",
        "--name",
        reg_name,
        "-p",
        f"127.0.0.1:{reg_port}:5000",
        "registry:2",
      ],
      check=True,
      capture_output=True,
      text=True,
    )
    _wait_for_registry(reg_port)

    digest_a = build_push(tag, "BUILD-A")
    digest_h = build_push(helper_tag, "HELPER-1")
    created_refs.extend([f"{repo}@{digest_a}", f"{helper_repo}@{digest_h}"])

    app1_manifest = f"""\
[app]
version = "1.0"
network_mode = "open"

[volumes.db]
kind = "data"

[run.main]
image = "{tag}"

[run.worker]
image = "{helper_tag}@{digest_h}"
"""
    simple_manifest = f"""\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "{tag}"
"""
    write_app("res-app1", app1_manifest)
    write_app("res-app2", simple_manifest)
    write_app("res-stopped", simple_manifest)

    # 1. Start two apps on A (plus one stopped app resolved to A).
    for app in ("res-app1", "res-app2", "res-stopped"):
      res = kelso("start", app)
      assert res.returncode == 0, res.stderr
    assert kelso("stop", "res-stopped").returncode == 0

    ref_a = f"{tag}@{digest_a}"
    ref_h = f"{helper_tag}@{digest_h}"
    id_a = docker_out("image", "inspect", "--format", "{{.Id}}", ref_a)
    assert compose_image("res-app1", "main") == ref_a
    assert compose_image("res-app1", "worker") == ref_h
    assert compose_image("res-app2", "main") == ref_a
    assert compose_image("res-stopped", "main") == ref_a
    assert container_img_id("res-app1", "main") == id_a
    assert container_marker("res-app1", "main") == "BUILD-A"
    assert container_marker("res-app1", "worker") == "HELPER-1"
    assert container_marker("res-app2", "main") == "BUILD-A"

    db_file = root / "volumes" / "data" / "res-app1" / "db" / "state.txt"
    db_file.write_text("data-A")

    # 2. Move the same tag to build B; update only res-app1 and res-stopped.
    digest_b = build_push(tag, "BUILD-B")
    assert digest_b != digest_a
    ref_b = f"{tag}@{digest_b}"
    created_refs.append(f"{repo}@{digest_b}")

    upd1 = kelso("update", "res-app1")
    assert upd1.returncode == 0, upd1.stderr
    id_b = docker_out("image", "inspect", "--format", "{{.Id}}", ref_b)
    assert compose_image("res-app1", "main") == ref_b
    assert compose_image("res-app1", "worker") == ref_h
    assert container_img_id("res-app1", "main") == id_b
    assert container_marker("res-app1", "main") == "BUILD-B"

    upd_stopped = kelso("update", "res-stopped")
    assert upd_stopped.returncode == 0, upd_stopped.stderr
    assert compose_image("res-stopped", "main") == ref_b
    assert not docker_out("ps", "-q", "--filter", "label=kelso.app_id=res-stopped")

    # Confirm the pre-update backup holds A.
    ls1 = kelso("backup", "list", "res-app1")
    assert ls1.returncode == 0, ls1.stderr
    backup_a = next(
      line.split()[0]
      for line in ls1.stdout.splitlines()
      if "update" in line and re.match(r"^\d{8}-\d{6}\b", line.strip())
    )
    ctx = KelsoCtx(load_config_file(root / "config.toml"))
    restic = backup_lib.repository(ctx)
    [upd_b] = [b for b in backup_lib.backups(restic, "res-app1") if b.id == backup_a]
    assert digest_a in restic.dump(
      upd_b.snapshots["data"],
      "/kelso/app/res-app1/config.logtab",
      what="check resolved image",
    )

    # 3. Stop registry: cached restart of res-app2 needs no registry access and stays on A.
    subprocess.run(["docker", "stop", reg_name], check=True, capture_output=True)
    rst2 = kelso("restart", "res-app2")
    assert rst2.returncode == 0, rst2.stderr
    assert compose_image("res-app2", "main") == ref_a
    assert container_img_id("res-app2", "main") == id_a
    assert container_marker("res-app2", "main") == "BUILD-A"

    # Bring registry back and take a backup of res-app1 on B with updated data.
    subprocess.run(["docker", "start", reg_name], check=True, capture_output=True)
    _wait_for_registry(reg_port)
    db_file.write_text("data-B")
    bk_b = kelso("backup", "run", "res-app1")
    assert bk_b.returncode == 0, bk_b.stderr
    backup_b = bk_b.stdout.split("Backup ")[1].split()[0]

    # 4. Restore res-app1 to A (cached), verify compose ref, container ID, marker, and data
    # after start and after another restart.
    assert kelso("stop", "res-app1").returncode == 0
    rest_a = kelso("restore", "res-app1", backup_a, "-y")
    assert rest_a.returncode == 0, rest_a.stderr
    assert compose_image("res-app1", "main") == ref_a
    assert kelso("start", "res-app1").returncode == 0
    assert container_img_id("res-app1", "main") == id_a
    assert container_marker("res-app1", "main") == "BUILD-A"
    assert db_file.read_text() == "data-A"
    assert kelso("restart", "res-app1").returncode == 0
    assert container_img_id("res-app1", "main") == id_a
    assert container_marker("res-app1", "main") == "BUILD-A"
    assert db_file.read_text() == "data-A"

    # 5. Evict A from local Docker cache; verify offline failure makes no state change.
    assert kelso("stop", "res-app1").returncode == 0
    assert kelso("stop", "res-app2").returncode == 0
    subprocess.run(
      ["docker", "image", "rm", "-f", f"{repo}@{digest_a}"],
      check=True,
      capture_output=True,
    )
    assert (
      subprocess.run(
        ["docker", "image", "inspect", ref_a], capture_output=True
      ).returncode
      != 0
    )

    db_file.write_text("untouched-live")
    subprocess.run(["docker", "stop", reg_name], check=True, capture_output=True)
    failed = kelso("restore", "res-app1", backup_a, "-y")
    assert failed.returncode == 1
    assert digest_a in failed.stderr
    assert db_file.read_text() == "untouched-live"

    # 6. Bring registry back and restore A again to prove a real digest pull, then restore B.
    subprocess.run(["docker", "start", reg_name], check=True, capture_output=True)
    _wait_for_registry(reg_port)
    pulled_a = kelso("restore", "res-app1", backup_a, "-y")
    assert pulled_a.returncode == 0, pulled_a.stderr
    assert kelso("start", "res-app1").returncode == 0
    assert container_img_id("res-app1", "main") == docker_out(
      "image", "inspect", "--format", "{{.Id}}", ref_a
    )
    assert container_marker("res-app1", "main") == "BUILD-A"
    assert db_file.read_text() == "data-A"

    assert kelso("stop", "res-app1").returncode == 0
    rest_b = kelso("restore", "res-app1", backup_b, "-y")
    assert rest_b.returncode == 0, rest_b.stderr
    assert compose_image("res-app1", "main") == ref_b
    assert kelso("start", "res-app1").returncode == 0
    assert container_img_id("res-app1", "main") == id_b
    assert container_marker("res-app1", "main") == "BUILD-B"
    assert db_file.read_text() == "data-B"
  finally:
    for app in ("res-app1", "res-app2", "res-stopped"):
      kelso("stop", app)
    subprocess.run(["docker", "rm", "-f", reg_name], capture_output=True)
    subprocess.run(["docker", "image", "rm", "-f", *created_refs], capture_output=True)
