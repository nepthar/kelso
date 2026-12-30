import json

import pytest
import yaml

from kelso.lib import backup as backup_lib
from kelso.lib import image_check
from kelso.lib.config import load_config_file
from kelso.lib.image_pins import (
  IMAGE_PINS_META,
  ImagePin,
  canonical_repo,
  parse_pins,
  read_pins_from_logtab,
  split_image_ref,
)
from kelso.lib.kelso import KelsoCtx
from kelso.operations import load as load_ops
from kelso.operations.load import load
from kelso.operations.recover import purge, recover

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
  buildx: bool = True,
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
    "buildx": buildx,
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
    {"declared": IMG, "resolved": f"{REPO}@sha256:short"},
    {"declared": IMG, "resolved": f"{REPO}:latest@{DIGEST_A}"},
    {"declared": IMG, "resolved": f"other.io/demo@{DIGEST_A}"},
    {"declared": f"{REPO}:v1@{DIGEST_A}", "resolved": f"{REPO}@{DIGEST_B}"},
    {"declared": IMG, "resolved": ID_A},
    "not-a-mapping",
  ],
)
def test_invalid_pins_are_rejected(entry):
  with pytest.raises(ValueError):
    parse_pins({"main": entry})


def test_end_to_end_mutable_tag_update_restore_eviction_and_offline_restart(kelso_env):
  _write_bundle(kelso_env, "app1", _demo_manifest())
  _write_bundle(kelso_env, "app2", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))

  # Plain load stages an uncached app without pulling from the registry.
  assert kelso_env.run("load", "app1").returncode == 0
  assert not any(c[:1] == ["pull"] for c in _docker_calls(kelso_env))
  assert _compose(kelso_env, "app1")["services"]["main"]["image"] == IMG

  # First start resolves build A, pins it, and writes the digest into compose.yml.
  assert kelso_env.run("start", "app1").returncode == 0
  assert kelso_env.run("start", "app2").returncode == 0
  assert (
    _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"
  )
  assert (
    _compose(kelso_env, "app2")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"
  )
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

  # Update only app1 (same-tag update). Update backup must hold A's pin.
  updated = kelso_env.run("update", "app1")
  assert updated.returncode == 0, updated.stderr
  assert "newer image build(s)" in updated.stdout
  assert f"{DIGEST_A[:19]}… → {DIGEST_B[:19]}…" in updated.stdout
  assert (
    _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{REPO}@{DIGEST_B}"
  )
  assert (
    next(c for c in _containers(kelso_env) if c["app_id"] == "app1")["image_id"] == ID_B
  )

  # Now image_check flags only app2.
  assert image_check.check_images(_ctx(kelso_env)) == {"app2": [IMG]}

  # Take registry offline: app2 still restarts on cached build A with zero registry calls.
  kelso_env.set_registry(_registry(DIGEST_B, ID_B, offline=True))
  before = len(_docker_calls(kelso_env))
  assert kelso_env.run("restart", "app2").returncode == 0
  assert (
    _compose(kelso_env, "app2")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"
  )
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
  # Preview shows digest change separately from manifest changes, and pinned status.
  preview_out = kelso_env.run("restore", "app1", backup_a, input="n\n", tty=True).stdout
  assert "pinned by digest" in preview_out
  assert "Image digests" in preview_out
  assert f"{DIGEST_B[:19]}… → {DIGEST_A[:19]}…" in preview_out
  assert "unpinned" not in preview_out

  # Restore A while cached, start, and restart: verify digest, image ID, and data.
  assert kelso_env.run("restore", "app1", backup_a, "-y").returncode == 0
  assert (
    _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"
  )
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
  assert ["pull", f"{REPO}@{DIGEST_A}"] in _docker_calls(kelso_env)[before:]
  assert (
    _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"
  )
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
  assert (
    _compose(kelso_env, "app1")["services"]["main"]["image"] == f"{REPO}@{DIGEST_B}"
  )


def test_update_without_buildx_uses_pull_digest_and_verifies_locally(kelso_env):
  _write_bundle(kelso_env, "nobx", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_A, ID_A, buildx=False))
  assert kelso_env.run("start", "nobx").returncode == 0
  assert (
    _compose(kelso_env, "nobx")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"
  )

  kelso_env.set_registry(_registry(DIGEST_B, ID_B, buildx=False))
  assert kelso_env.run("update", "nobx", "--no-backup").returncode == 0
  assert (
    _compose(kelso_env, "nobx")["services"]["main"]["image"] == f"{REPO}@{DIGEST_B}"
  )


def test_multi_unit_startup_job_platform_explicit_pin_and_compose_run(kelso_env):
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
[run.main.compose]
platform = "linux/amd64"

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

  # Plain load immediately pins the explicit digest unit without pulling.
  assert kelso_env.run("load", "multi").returncode == 0
  compose = _compose(kelso_env, "multi")
  assert (
    compose["services"]["main"]["image"]
    == f"ghcr.io/immich-app/immich-server@{DIGEST_C}"
  )
  assert compose["services"]["main"]["platform"] == "linux/amd64"
  assert compose["services"]["migrate"]["image"] == IMG

  # Running a command on the stopped app pins the unit before compose run.
  assert kelso_env.run("cmd", "multi", "check").returncode == 0
  assert (
    _compose(kelso_env, "multi")["services"]["migrate"]["image"] == f"{REPO}@{DIGEST_A}"
  )

  # Explicit manifest digests stay pinned during image_check.
  assert image_check.check_images(_ctx(kelso_env)) == {}


def test_pull_policy_never_and_local_only_images_never_pull(kelso_env):
  manifest = _demo_manifest(extra='[run.main.compose]\npull_policy = "never"\n')
  _write_bundle(kelso_env, "never-app", manifest)
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  # Local-only image without RepoDigests.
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
  assert _ctx(kelso_env).app_store("never-app").get_meta(IMAGE_PINS_META) is None
  assert _compose(kelso_env, "never-app")["services"]["main"]["image"] == IMG

  assert kelso_env.run("update", "never-app", "--no-backup").returncode == 0
  assert not any(c[:1] == ["pull"] for c in _docker_calls(kelso_env))


def test_existing_running_container_uses_verified_image_not_moved_tag(kelso_env):
  _write_bundle(kelso_env, "legacy", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_B, ID_B))
  # Simulate an existing container running build A while the local tag already moved to B.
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
        "ID": ID_B,
        "Repository": REPO,
        "Tag": "latest",
        "Digest": DIGEST_B,
        "RepoDigests": [f"{REPO}@{DIGEST_B}"],
        "Size": "10MB",
      },
    ]
  )
  assert kelso_env.run("load", "legacy").returncode == 0
  # Clear pins as if loaded before pinning existed, and attach running container on A.
  _ctx(kelso_env).app_store("legacy").set_meta(IMAGE_PINS_META, None)
  kelso_env.set_containers(
    [
      {
        "app_id": "legacy",
        "run_unit": "main",
        "id": "legacy-running-1",
        "state": "running",
        "image": IMG,
        "image_id": ID_A,
      }
    ]
  )

  assert kelso_env.run("start", "legacy").returncode == 0
  assert (
    _compose(kelso_env, "legacy")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"
  )


def test_update_failures_before_and_after_switch_and_candidate_validation(
  kelso_env, monkeypatch
):
  bundle = _write_bundle(kelso_env, "upd", _demo_manifest(version="1.0"))
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("start", "upd").returncode == 0
  assert _compose(kelso_env, "upd")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"

  # Candidate pin for a different image is rejected before commit; old pins stay intact.
  assert kelso_env.run("stop", "upd").returncode == 0
  bad_pin = {"main": ImagePin(declared="other:latest", resolved=f"other@{DIGEST_B}")}
  with pytest.raises(ValueError, match="does not match manifest image"):
    load("upd", bundle, _ctx(kelso_env), image_pins=bad_pin)
  assert (
    _ctx(kelso_env).app_store("upd").get_meta(IMAGE_PINS_META)["main"]["resolved"]
    == f"{REPO}@{DIGEST_A}"
  )

  # Failure before switch (offline registry pull failure) retains old pins.
  assert kelso_env.run("start", "upd").returncode == 0
  kelso_env.set_registry(_registry(DIGEST_B, ID_B, offline=True))
  failed_pull = kelso_env.run("update", "upd")
  assert failed_pull.returncode == 1
  assert (
    _ctx(kelso_env).app_store("upd").get_meta(IMAGE_PINS_META)["main"]["resolved"]
    == f"{REPO}@{DIGEST_A}"
  )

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
  assert _compose(kelso_env, "upd")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"


def test_cleanup_preserves_untagged_pinned_image(kelso_env):
  _write_bundle(kelso_env, "pinned", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("start", "pinned").returncode == 0
  assert kelso_env.run("stop", "pinned").returncode == 0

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


def test_whole_host_recovery_restores_and_pulls_pinned_digests(kelso_env):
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
  assert _compose(kelso_env, "rec")["services"]["main"]["image"] == f"{REPO}@{DIGEST_A}"
  pins = read_pins_from_logtab(kelso_env.app_logtab("rec"))
  assert pins == {"main": {"declared": IMG, "resolved": f"{REPO}@{DIGEST_A}"}}


def test_reload_drops_removed_units_and_never_copies_bundle_pins(kelso_env):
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
  assert set(_ctx(kelso_env).app_store("shrink").get_meta(IMAGE_PINS_META)) == {
    "main",
    "worker",
  }

  # Drop worker and drop a rogue pins file into the bundle; reload removes worker
  # and keeps main's pin without trusting any bundle file.
  (bundle / "image_pins.json").write_text(
    json.dumps({"main": {"declared": IMG, "resolved": f"{REPO}@{DIGEST_B}"}})
  )
  (bundle / "manifest.toml").write_text(_demo_manifest())
  assert kelso_env.run("reload", "shrink").returncode == 0
  pins = _ctx(kelso_env).app_store("shrink").get_meta(IMAGE_PINS_META)
  assert set(pins) == {"main"}
  assert pins["main"]["resolved"] == f"{REPO}@{DIGEST_A}"


def test_local_only_default_policy_and_restart_of_legacy_running_app(kelso_env):
  # Local-only image with default pull_policy never pulls from the registry.
  _write_bundle(kelso_env, "local-dev", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_B, ID_B))
  kelso_env.set_images(
    [{"ID": "local123", "Repository": REPO, "Tag": "latest", "Size": "5MB"}]
  )
  assert kelso_env.run("start", "local-dev").returncode == 0
  assert not any(c[:1] == ["pull"] for c in _docker_calls(kelso_env))
  assert _compose(kelso_env, "local-dev")["services"]["main"]["image"] == IMG

  # Legacy unpinned running container survives `restart` without jumping to moved tag B.
  _write_bundle(kelso_env, "legacy-restart", _demo_manifest())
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
        "ID": ID_B,
        "Repository": REPO,
        "Tag": "latest",
        "Digest": DIGEST_B,
        "RepoDigests": [f"{REPO}@{DIGEST_B}"],
        "Size": "10MB",
      },
    ]
  )
  assert kelso_env.run("load", "legacy-restart").returncode == 0
  _ctx(kelso_env).app_store("legacy-restart").set_meta(IMAGE_PINS_META, None)
  kelso_env.set_containers(
    [
      {
        "app_id": "legacy-restart",
        "run_unit": "main",
        "id": "legacy-r1",
        "state": "running",
        "image": IMG,
        "image_id": ID_A,
      }
    ]
  )
  assert kelso_env.run("restart", "legacy-restart").returncode == 0
  assert (
    _compose(kelso_env, "legacy-restart")["services"]["main"]["image"]
    == f"{REPO}@{DIGEST_A}"
  )


def test_cmd_on_stopped_app_pins_only_target_unit_and_never_skips_image_check(
  kelso_env,
):
  manifest = f"""\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "localhost:5000/other:latest"

[run.tool]
image = "{IMG}"

[commands.ping]
run_unit = "tool"
cmd = "true"
"""
  _write_bundle(kelso_env, "cmd-app", manifest)
  # Only IMG is in the registry; `other` would fail if cmd tried to pull all units.
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("load", "cmd-app").returncode == 0
  assert kelso_env.run("cmd", "cmd-app", "ping").returncode == 0
  pins = _ctx(kelso_env).app_store("cmd-app").get_meta(IMAGE_PINS_META)
  assert set(pins) == {"tool"}

  # `pull_policy = "never"` is skipped by image_check even when cached locally.
  _write_bundle(
    kelso_env,
    "never-check",
    _demo_manifest(extra='[run.main.compose]\npull_policy = "never"\n'),
  )
  kelso_env.set_registry(_registry(DIGEST_B, ID_B))
  assert kelso_env.run("load", "never-check").returncode == 0
  assert "never-check" not in image_check.check_images(_ctx(kelso_env))


def test_backup_update_and_restart_never_silently_upgrade_unpinned_app(kelso_env):
  _write_bundle(kelso_env, "legacy-op", _demo_manifest())
  kelso_env.set_registry(_registry(DIGEST_B, ID_B))
  two_builds = [
    {
      "ID": ID_A,
      "Repository": REPO,
      "Tag": "<none>",
      "Digest": DIGEST_A,
      "RepoDigests": [f"{REPO}@{DIGEST_A}"],
      "Size": "10MB",
    },
    {
      "ID": ID_B,
      "Repository": REPO,
      "Tag": "latest",
      "Digest": DIGEST_B,
      "RepoDigests": [f"{REPO}@{DIGEST_B}"],
      "Size": "10MB",
    },
  ]
  kelso_env.set_images(two_builds)
  assert kelso_env.run("load", "legacy-op").returncode == 0

  # 1. Backup captures running build A before stopping and restarts on A.
  _ctx(kelso_env).app_store("legacy-op").set_meta(IMAGE_PINS_META, None)
  kelso_env.set_containers(
    [
      {
        "app_id": "legacy-op",
        "run_unit": "main",
        "id": "legacy-a",
        "state": "running",
        "image": IMG,
        "image_id": ID_A,
      }
    ]
  )
  assert kelso_env.run("backup", "run", "legacy-op").returncode == 0
  assert (
    _compose(kelso_env, "legacy-op")["services"]["main"]["image"]
    == f"{REPO}@{DIGEST_A}"
  )
  assert _containers(kelso_env)[0]["image_id"] == ID_A

  # 2. Update captures running build A into its pre-update backup before switching to B.
  _ctx(kelso_env).app_store("legacy-op").set_meta(IMAGE_PINS_META, None)
  kelso_env.set_containers(
    [
      {
        "app_id": "legacy-op",
        "run_unit": "main",
        "id": "legacy-a",
        "state": "running",
        "image": IMG,
        "image_id": ID_A,
      }
    ]
  )
  assert kelso_env.run("update", "legacy-op").returncode == 0
  assert (
    _compose(kelso_env, "legacy-op")["services"]["main"]["image"]
    == f"{REPO}@{DIGEST_B}"
  )
  [upd_b] = [
    b
    for b in backup_lib.backups(backup_lib.repository(_ctx(kelso_env)), "legacy-op")
    if b.reason == "update"
  ]
  restic = backup_lib.repository(_ctx(kelso_env))
  saved_cfg = restic.dump(
    upd_b.snapshots["data"], "/kelso/app/legacy-op/config.logtab", what="check pin"
  )
  assert DIGEST_A in saved_cfg

  # 3. Unavailable running-container association refuses restart/backup instead of switching to B.
  _ctx(kelso_env).app_store("legacy-op").set_meta(IMAGE_PINS_META, None)
  kelso_env.set_images(
    [
      {"ID": ID_A, "Repository": "<none>", "Tag": "<none>", "Size": "10MB"},
      two_builds[1],
    ]
  )
  kelso_env.set_containers(
    [
      {
        "app_id": "legacy-op",
        "run_unit": "main",
        "id": "legacy-unverified",
        "state": "running",
        "image": IMG,
        "image_id": ID_A,
      }
    ]
  )
  for cmd in (("restart", "legacy-op"), ("backup", "run", "legacy-op")):
    refused = kelso_env.run(*cmd)
    assert refused.returncode == 1
    assert "kelso update legacy-op" in refused.stderr
    assert _containers(kelso_env)[0]["id"] == "legacy-unverified"


def test_restore_checks_requested_platform_locally_and_after_pull(kelso_env):
  manifest = _demo_manifest(
    extra='[run.main.compose]\nplatform = "linux/amd64"\npull_policy = "never"\n'
  )
  _write_bundle(kelso_env, "plat-app", manifest)
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  # Seed linux/amd64 locally to take backup with pin.
  kelso_env.set_images(
    [
      {
        "ID": ID_A,
        "Repository": REPO,
        "Tag": "latest",
        "Digest": DIGEST_A,
        "RepoDigests": [f"{REPO}@{DIGEST_A}"],
        "Platform": "linux/amd64",
        "Size": "10MB",
      }
    ]
  )
  assert kelso_env.run("load", "plat-app").returncode == 0
  db = kelso_env.volumes_root / "data" / "plat-app" / "db" / "data.txt"
  db.write_text("v1")
  taken = kelso_env.run("backup", "run", "plat-app")
  assert taken.returncode == 0, taken.stderr
  backup_id = taken.stdout.split("Backup ")[1].split()[0]

  # Replace local image with ONLY the arm64 variant; restore must refuse before writing.
  db.write_text("v2")
  kelso_env.set_images(
    [
      {
        "ID": "sha256:" + "8" * 64,
        "Repository": REPO,
        "Tag": "latest",
        "Digest": DIGEST_A,
        "RepoDigests": [f"{REPO}@{DIGEST_A}"],
        "Platform": "linux/arm64",
        "Size": "10MB",
      }
    ]
  )
  refused = kelso_env.run("restore", "plat-app", backup_id, "-y")
  assert refused.returncode == 1
  assert "linux/amd64" in refused.stderr and DIGEST_A in refused.stderr
  assert db.read_text() == "v2"

  # With pulling allowed, a wrong-platform pull fails verification before restore;
  # a matching-platform pull succeeds and restores data.
  _write_bundle(
    kelso_env,
    "plat-pull",
    _demo_manifest(extra='[run.main.compose]\nplatform = "linux/amd64"\n'),
  )
  kelso_env.set_images([])
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("start", "plat-pull").returncode == 0
  assert kelso_env.run("stop", "plat-pull").returncode == 0
  p_db = kelso_env.volumes_root / "data" / "plat-pull" / "db" / "data.txt"
  p_db.write_text("v1")
  p_taken = kelso_env.run("backup", "run", "plat-pull")
  assert p_taken.returncode == 0, p_taken.stderr
  p_bid = p_taken.stdout.split("Backup ")[1].split()[0]

  p_db.write_text("v2")
  kelso_env.set_images(
    [
      {
        "ID": "sha256:" + "8" * 64,
        "Repository": REPO,
        "Tag": "latest",
        "Digest": DIGEST_A,
        "RepoDigests": [f"{REPO}@{DIGEST_A}"],
        "Platform": "linux/arm64",
        "Size": "10MB",
      }
    ]
  )
  bad_reg = _registry(DIGEST_A, ID_A)
  bad_reg["digests"][f"{REPO}@{DIGEST_A}"]["platform"] = "linux/arm64"
  kelso_env.set_registry(bad_reg)
  bad_pull = kelso_env.run("restore", "plat-pull", p_bid, "-y")
  assert bad_pull.returncode == 1
  assert "linux/amd64" in bad_pull.stderr
  assert p_db.read_text() == "v2"

  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  ok_pull = kelso_env.run("restore", "plat-pull", p_bid, "-y")
  assert ok_pull.returncode == 0, ok_pull.stderr
  assert p_db.read_text() == "v1"
  assert any(
    c[:3] == ["pull", "--platform", "linux/amd64"] for c in _docker_calls(kelso_env)
  )


def test_restore_verifies_explicit_manifest_digests_without_metadata_pins(kelso_env):
  explicit_img = f"{REPO}:v1@{DIGEST_A}"
  _write_bundle(kelso_env, "exp-app", _demo_manifest(image=explicit_img))
  kelso_env.set_registry(_registry(DIGEST_A, ID_A))
  assert kelso_env.run("load", "exp-app").returncode == 0
  # Clear metadata pins to simulate a backup made before this PR.
  _ctx(kelso_env).app_store("exp-app").set_meta(IMAGE_PINS_META, None)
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


def test_whole_host_recovery_warns_about_unpinned_images(kelso_env):
  _write_bundle(kelso_env, "unpinned-rec", _demo_manifest())
  assert kelso_env.run("load", "unpinned-rec").returncode == 0
  assert kelso_env.run("backup", "run").returncode == 0

  purge(_ctx(kelso_env))
  recovered = kelso_env.run("restore", str(kelso_env.root / "backups"), "-y")
  assert recovered.returncode == 0, recovered.stderr
  assert "unpinned image tags" in recovered.stdout
  assert f"unpinned-rec: {IMG}" in recovered.stdout
  assert recovered.stdout.index("unpinned image tags") < recovered.stdout.index(
    "kelso up"
  )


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
def test_real_docker_controlled_registry_pin_lifecycle(tmp_path):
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

  reg_name = f"kelso-pin-reg-{uuid.uuid4().hex[:8]}"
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
    write_app("pin-app1", app1_manifest)
    write_app("pin-app2", simple_manifest)
    write_app("pin-stopped", simple_manifest)

    # 1. Start two apps on A (plus one stopped app pinned on A).
    for app in ("pin-app1", "pin-app2", "pin-stopped"):
      res = kelso("start", app)
      assert res.returncode == 0, res.stderr
    assert kelso("stop", "pin-stopped").returncode == 0

    pin_a = f"{repo}@{digest_a}"
    pin_h = f"{helper_repo}@{digest_h}"
    id_a = docker_out("image", "inspect", "--format", "{{.Id}}", pin_a)
    assert compose_image("pin-app1", "main") == pin_a
    assert compose_image("pin-app1", "worker") == pin_h
    assert compose_image("pin-app2", "main") == pin_a
    assert compose_image("pin-stopped", "main") == pin_a
    assert container_img_id("pin-app1", "main") == id_a
    assert container_marker("pin-app1", "main") == "BUILD-A"
    assert container_marker("pin-app1", "worker") == "HELPER-1"
    assert container_marker("pin-app2", "main") == "BUILD-A"

    db_file = root / "volumes" / "data" / "pin-app1" / "db" / "state.txt"
    db_file.write_text("data-A")

    # 2. Move the same tag to build B; update only pin-app1 and pin-stopped.
    digest_b = build_push(tag, "BUILD-B")
    assert digest_b != digest_a
    pin_b = f"{repo}@{digest_b}"
    created_refs.append(pin_b)

    upd1 = kelso("update", "pin-app1")
    assert upd1.returncode == 0, upd1.stderr
    id_b = docker_out("image", "inspect", "--format", "{{.Id}}", pin_b)
    assert compose_image("pin-app1", "main") == pin_b
    assert compose_image("pin-app1", "worker") == pin_h
    assert container_img_id("pin-app1", "main") == id_b
    assert container_marker("pin-app1", "main") == "BUILD-B"

    upd_stopped = kelso("update", "pin-stopped")
    assert upd_stopped.returncode == 0, upd_stopped.stderr
    assert compose_image("pin-stopped", "main") == pin_b
    assert not docker_out("ps", "-q", "--filter", "label=kelso.app_id=pin-stopped")

    # Confirm the pre-update backup holds A.
    ls1 = kelso("backup", "list", "pin-app1")
    assert ls1.returncode == 0, ls1.stderr
    backup_a = next(
      line.split()[0]
      for line in ls1.stdout.splitlines()
      if "update" in line and re.match(r"^\d{8}-\d{6}\b", line.strip())
    )
    ctx = KelsoCtx(load_config_file(root / "config.toml"))
    restic = backup_lib.repository(ctx)
    [upd_b] = [b for b in backup_lib.backups(restic, "pin-app1") if b.id == backup_a]
    assert digest_a in restic.dump(
      upd_b.snapshots["data"], "/kelso/app/pin-app1/config.logtab", what="check pin"
    )

    # 3. Stop registry: cached restart of pin-app2 needs no registry access and stays on A.
    subprocess.run(["docker", "stop", reg_name], check=True, capture_output=True)
    rst2 = kelso("restart", "pin-app2")
    assert rst2.returncode == 0, rst2.stderr
    assert compose_image("pin-app2", "main") == pin_a
    assert container_img_id("pin-app2", "main") == id_a
    assert container_marker("pin-app2", "main") == "BUILD-A"

    # Bring registry back and take a backup of pin-app1 on B with updated data.
    subprocess.run(["docker", "start", reg_name], check=True, capture_output=True)
    _wait_for_registry(reg_port)
    db_file.write_text("data-B")
    bk_b = kelso("backup", "run", "pin-app1")
    assert bk_b.returncode == 0, bk_b.stderr
    backup_b = bk_b.stdout.split("Backup ")[1].split()[0]

    # 4. Restore pin-app1 to A (cached), verify compose ref, container ID, marker, and data
    # after start and after another restart.
    assert kelso("stop", "pin-app1").returncode == 0
    rest_a = kelso("restore", "pin-app1", backup_a, "-y")
    assert rest_a.returncode == 0, rest_a.stderr
    assert compose_image("pin-app1", "main") == pin_a
    assert kelso("start", "pin-app1").returncode == 0
    assert container_img_id("pin-app1", "main") == id_a
    assert container_marker("pin-app1", "main") == "BUILD-A"
    assert db_file.read_text() == "data-A"
    assert kelso("restart", "pin-app1").returncode == 0
    assert container_img_id("pin-app1", "main") == id_a
    assert container_marker("pin-app1", "main") == "BUILD-A"
    assert db_file.read_text() == "data-A"

    # 5. Evict A from local Docker cache; verify offline failure makes no state change.
    assert kelso("stop", "pin-app1").returncode == 0
    assert kelso("stop", "pin-app2").returncode == 0
    subprocess.run(
      ["docker", "image", "rm", "-f", pin_a], check=True, capture_output=True
    )
    assert (
      subprocess.run(
        ["docker", "image", "inspect", pin_a], capture_output=True
      ).returncode
      != 0
    )

    db_file.write_text("untouched-live")
    subprocess.run(["docker", "stop", reg_name], check=True, capture_output=True)
    failed = kelso("restore", "pin-app1", backup_a, "-y")
    assert failed.returncode == 1
    assert digest_a in failed.stderr
    assert db_file.read_text() == "untouched-live"

    # 6. Bring registry back and restore A again to prove a real digest pull, then restore B.
    subprocess.run(["docker", "start", reg_name], check=True, capture_output=True)
    _wait_for_registry(reg_port)
    pulled_a = kelso("restore", "pin-app1", backup_a, "-y")
    assert pulled_a.returncode == 0, pulled_a.stderr
    assert kelso("start", "pin-app1").returncode == 0
    assert container_img_id("pin-app1", "main") == docker_out(
      "image", "inspect", "--format", "{{.Id}}", pin_a
    )
    assert container_marker("pin-app1", "main") == "BUILD-A"
    assert db_file.read_text() == "data-A"

    assert kelso("stop", "pin-app1").returncode == 0
    rest_b = kelso("restore", "pin-app1", backup_b, "-y")
    assert rest_b.returncode == 0, rest_b.stderr
    assert compose_image("pin-app1", "main") == pin_b
    assert kelso("start", "pin-app1").returncode == 0
    assert container_img_id("pin-app1", "main") == id_b
    assert container_marker("pin-app1", "main") == "BUILD-B"
    assert db_file.read_text() == "data-B"
  finally:
    for app in ("pin-app1", "pin-app2", "pin-stopped"):
      kelso("stop", app)
    subprocess.run(["docker", "rm", "-f", reg_name], capture_output=True)
    subprocess.run(["docker", "image", "rm", "-f", *created_refs], capture_output=True)
