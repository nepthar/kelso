import pytest

import kelso.lib.image_check as image_check
from kelso.lib.config import load_config_file
from kelso.lib.docker import DockerError
from kelso.lib.kelso import KelsoCtx

APP = "img-app"


OLD = "sha256:" + "0" * 64
NEW = "sha256:" + "1" * 64


@pytest.fixture
def app(kelso_env, monkeypatch):
  bundle = kelso_env.local_repo / f"{APP}.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(
    '[app]\nversion = "1.0"\nnetwork_mode = "open"\n\n[run.main]\nimage = "alpine:latest"\n'
  )
  kelso_env.set_registry(
    {
      "tags": {"alpine:latest": {"digest": OLD, "id": "sha256:" + "a" * 64}},
      "digests": {
        f"alpine@{OLD}": {"id": "sha256:" + "a" * 64},
        f"alpine@{NEW}": {"id": "sha256:" + "b" * 64},
      },
    }
  )
  assert kelso_env.run("load", APP).returncode == 0
  return lambda: image_check.check_images(KelsoCtx(load_config_file(kelso_env.config)))


def registry_says(monkeypatch, digest: str | None) -> None:
  def answer(image: str) -> str:
    if digest is None:
      raise DockerError(["buildx"], 1, "registry unreachable")
    return digest

  monkeypatch.setattr(image_check, "registry_digest", answer)


def test_a_newer_build_shows_until_update_pulls_it(kelso_env, monkeypatch, app):
  registry_says(monkeypatch, OLD)
  assert app() == {}
  assert "newer image" not in kelso_env.run("ps").stdout

  registry_says(monkeypatch, NEW)
  assert app() == {APP: ["alpine:latest"]}
  assert "1.0 (newer image)" in kelso_env.run("ps").stdout

  assert kelso_env.run("update", APP, "--no-backup").returncode == 0
  assert "newer image" not in kelso_env.run("ps").stdout


def test_an_unreachable_registry_keeps_what_was_found(kelso_env, monkeypatch, app):
  registry_says(monkeypatch, NEW)
  app()
  registry_says(monkeypatch, None)
  assert app() == {APP: ["alpine:latest"]}


@pytest.mark.parametrize("action", ["update", "purge"])
def test_registry_reply_after_app_changes(kelso_env, monkeypatch, app, action):
  def answer(image):
    if action == "update":
      kelso_env.set_registry(
        {
          "tags": {image: {"digest": NEW, "id": "sha256:" + "b" * 64}},
          "digests": {f"alpine@{NEW}": {"id": "sha256:" + "b" * 64}},
        }
      )
      result = kelso_env.run("update", APP, "--no-backup")
    else:
      result = kelso_env.run("rm", "--purge", APP, "-y")
    assert result.returncode == 0, result.stderr
    return NEW

  monkeypatch.setattr(image_check, "registry_digest", answer)
  assert app() == {}
  if action == "purge":
    assert not kelso_env.app_logtab(APP).exists()
  else:
    assert "newer image" not in kelso_env.run("ps").stdout
