import json
from pathlib import Path

import pytest

MANIFEST = """\
[app]
version = "1.0"
network_mode = "open"

[run.main]
image = "python:3.12-alpine"
cmd = ["/app/start.sh"]
volumes = { app = "/app" }
routes = { main = { port = "8080" } }

[volumes.app]
kind = "app"
"""

START = "#!/bin/sh\nexec python -m http.server 8080 --bind 0.0.0.0\n"


def _bundle(root: Path, manifest: str = MANIFEST, start: str | None = START) -> Path:
  bundle = root / "checked.klso"
  (bundle / "app").mkdir(parents=True)
  (bundle / "manifest.toml").write_text(manifest)
  if start is not None:
    (bundle / "app" / "start.sh").write_text(start)
    (bundle / "app" / "start.sh").chmod(0o755)
  return bundle


def _check(kelso_env, bundle: Path) -> tuple[int, dict]:
  done = kelso_env.run("check", str(bundle), "--json")
  return done.returncode, json.loads(done.stdout)


def test_a_sound_bundle_has_nothing_to_report(kelso_env):
  bundle = _bundle(kelso_env.root)

  done = kelso_env.run("check", str(bundle))

  assert (done.returncode, done.stdout) == (0, "No problems found in checked.klso\n")
  assert not (kelso_env.run_root / "checked").exists()


def test_every_manifest_error_is_reported_together(kelso_env):
  manifest = MANIFEST.replace('kind = "app"', 'kind = "nope"') + "\n[oops]\n"
  code, found = _check(kelso_env, _bundle(kelso_env.root, manifest))

  assert code == 1
  message = found["problems"][0]["message"]
  assert "2 validation error(s)" in message
  assert "volumes.app.kind" in message and "oops" in message


def test_a_folder_that_is_not_a_bundle_is_a_problem(kelso_env):
  code, found = _check(kelso_env, kelso_env.root)

  assert code == 1
  assert "directory name must end in .klso" in found["problems"][0]["message"]


def test_a_volume_whose_files_are_missing_is_a_problem(kelso_env):
  manifest = MANIFEST + '\n[volumes.conf]\nkind = "app"\nsrc = "etc/app.toml"\n'
  code, found = _check(kelso_env, _bundle(kelso_env.root, manifest))

  assert code == 1
  assert [f["subject"] for f in found["problems"]] == ["[volumes.conf]"]
  assert "names etc/app.toml, which is not in" in found["problems"][0]["message"]


def test_a_start_script_that_is_missing_or_not_executable_is_a_problem(kelso_env):
  bundle = _bundle(kelso_env.root, start=None)
  code, found = _check(kelso_env, bundle)
  assert code == 1
  assert (
    "app/start.sh in the bundle, and that file is not there"
    in (found["problems"][0]["message"])
  )

  script = bundle / "app" / "start.sh"
  script.write_text(START)
  script.chmod(0o644)
  code, found = _check(kelso_env, bundle)
  assert code == 1
  assert found["problems"][0]["subject"] == "[run.main]"
  assert f"Run `chmod +x {script}`." in found["problems"][0]["message"]


def test_guesses_about_the_server_are_warnings_and_exit_0(kelso_env):
  start = "#!/bin/sh\nexec uvicorn app:app --host 127.0.0.1 --port 8000\n"
  manifest = MANIFEST.replace("python:3.12-alpine", "python")
  code, found = _check(kelso_env, _bundle(kelso_env.root, manifest, start))

  assert (code, found["problems"]) == (0, [])
  image, loopback, port = (f["message"] for f in found["warnings"])
  assert image.startswith("image python names no version")
  assert loopback.startswith("app/start.sh:2 looks like a server listening on loopback")
  assert port.startswith("route main is on port 8080, which nothing")


def test_a_markdown_bundle_is_checked_the_same_way(kelso_env):
  bundle = kelso_env.root / "checked.klso.md"
  bundle.write_text(
    f'```toml klso_path="manifest.toml"\n{MANIFEST}```\n\n'
    f'```sh klso_path="app/start.sh"\n{START}```\n'
  )

  code, found = _check(kelso_env, bundle)

  assert code == 1
  assert (
    'Write its block as klso_path="app/start.sh:+x".'
    in (found["problems"][0]["message"])
  )

  bundle.write_text(
    bundle.read_text().replace('path="app/start.sh', 'path="app/start.sh:+x')
  )
  assert _check(kelso_env, bundle) == (0, {"problems": [], "warnings": []})


@pytest.mark.parametrize("markdown", [False, True])
def test_a_build_folder_without_a_dockerfile_is_a_problem(kelso_env, markdown):
  manifest = MANIFEST.replace('image = "python:3.12-alpine"', 'build = "app"')
  if markdown:
    bundle = kelso_env.root / "checked.klso.md"
    bundle.write_text(
      f'```toml klso_path="manifest.toml"\n{manifest}```\n\n'
      f'```sh klso_path="app/start.sh:+x"\n{START}```\n'
    )
    fix = "Add a file block for app/Dockerfile, or fix build."
  else:
    bundle = _bundle(kelso_env.root, manifest)
    fix = "has no Dockerfile. Add one, or fix build."

  code, found = _check(kelso_env, bundle)
  assert code == 1
  assert found["problems"][0]["subject"] == "[run.main]"
  assert fix in found["problems"][0]["message"]

  dockerfile = "FROM python:3.12-alpine\nCOPY . /app\n"
  if markdown:
    bundle.write_text(
      f'{bundle.read_text()}\n```docker klso_path="app/Dockerfile"\n{dockerfile}```\n'
    )
  else:
    (bundle / "app" / "Dockerfile").write_text(dockerfile)
  assert _check(kelso_env, bundle) == (0, {"problems": [], "warnings": []})


def test_self_linking_bundle_fails_check_and_load_cleanly(kelso_env):
  bundle = _bundle(kelso_env.root, MANIFEST)
  (bundle / "loop").symlink_to(".")
  code, found = _check(kelso_env, bundle)
  assert code == 1
  assert "loops back inside the bundle" in found["problems"][0]["message"]

  loaded = kelso_env.run("load", str(bundle))
  assert loaded.returncode == 1
  assert "loops back inside the bundle" in loaded.stderr
  assert "Traceback" not in loaded.stderr
