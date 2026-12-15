import pytest

import kelso.lib.image_check as image_check
from kelso.lib.config import load_config_file
from kelso.lib.docker import DockerError
from kelso.lib.kelso import KelsoCtx

APP = "img-app"


@pytest.fixture
def app(kelso_env, monkeypatch):
  bundle = kelso_env.local_repo / f"{APP}.klso"
  (bundle / "web").mkdir(parents=True)
  (bundle / "web" / "Dockerfile").write_text("FROM alpine:3\n")
  (bundle / "manifest.toml").write_text(
    '[app]\nversion = "1.0"\nnetwork_mode = "open"\n\n[run.main]\nimage = "alpine:latest"\n'
    '\n[run.web]\nbuild = "web"\n'
  )
  assert kelso_env.run("load", APP).returncode == 0
  monkeypatch.setattr(image_check, "has_buildx", lambda: True)
  monkeypatch.setattr(image_check, "local_digests", lambda image: {"sha256:old"})
  return lambda: image_check.check_images(KelsoCtx(load_config_file(kelso_env.config)))


def registry_says(monkeypatch, digest: str | None) -> None:
  def answer(image: str) -> str:
    if digest is None:
      raise DockerError(["buildx"], 1, "registry unreachable")
    return digest

  monkeypatch.setattr(image_check, "registry_digest", answer)


def test_a_newer_build_shows_until_update_pulls_it(kelso_env, monkeypatch, app):
  registry_says(monkeypatch, "sha256:old")
  assert app() == {}
  assert "newer image" not in kelso_env.run("ps").stdout

  registry_says(monkeypatch, "sha256:new")
  assert app() == {APP: ["alpine:latest"]}
  assert "1.0 (newer image)" in kelso_env.run("ps").stdout

  assert kelso_env.run("update", APP, "--no-backup").returncode == 0
  assert "newer image" not in kelso_env.run("ps").stdout


def test_an_unreachable_registry_keeps_what_was_found(kelso_env, monkeypatch, app):
  registry_says(monkeypatch, "sha256:new")
  app()
  registry_says(monkeypatch, None)
  assert app() == {APP: ["alpine:latest"]}
