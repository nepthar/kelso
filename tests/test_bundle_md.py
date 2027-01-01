import runpy
from pathlib import Path

import pytest

from kelso.lib.bundle import BundleFolder, BundleMdFile, load_bundle, scan_bundles
from kelso.lib.doctor import diagnose
from kelso.lib.manifest import SessionBrowserSignIn

MD_APP = """\
# A tiny bundle, as one auditable file.

```toml klso_path="manifest.toml"
[app]
version      = "0.1.0"
display_name = "Markdown demo"
description  = "A bundle distributed as a single markdown file"
network_mode = "open"

[volumes]
hello = { kind = "app", src = "bin/hello.sh" }

[run.main]
image   = "alpine:latest"
cmd     = ["/bin/sh", "-c", "/app/hello.sh"]
volumes = { hello = "/app/hello.sh" }
restart = "no"
```

```bash klso_path="bin/hello.sh:+x"
echo "hello from markdown"
```
"""


def write_md_bundle(parent: Path, app_id: str = "md-demo", body: str = MD_APP) -> Path:
  parent.mkdir(parents=True, exist_ok=True)
  path = parent / f"{app_id}.klso.md"
  path.write_text(body)
  return path


def test_load_bundle_md_parses_files(tmp_path: Path):
  bundle = load_bundle(write_md_bundle(tmp_path))
  assert isinstance(bundle, BundleMdFile)
  assert str(bundle.app_id) == "md-demo"
  assert sorted(f.path for f in bundle.files) == ["bin/hello.sh", "manifest.toml"]


def test_load_bundle_folder_still_loads(tmp_path: Path):
  folder = tmp_path / "plain.klso"
  folder.mkdir()
  (folder / "manifest.toml").write_text("[app]\nversion = '0.1.0'\n")
  bundle = load_bundle(folder)
  assert isinstance(bundle, BundleFolder)
  assert str(bundle.app_id) == "plain"


def test_folder_extract_opens_owner_only_files_to_other_users(tmp_path: Path):
  folder = tmp_path / "plain.klso"
  (folder / "src").mkdir(parents=True)
  (folder / "manifest.toml").write_text("[app]\nversion = '0.1.0'\n")
  (folder / "src" / "main.go").write_text("package main\n")
  (folder / "src" / "run.sh").write_text("#!/bin/sh\n")
  (folder / "manifest.toml").chmod(0o600)
  (folder / "src" / "main.go").chmod(0o600)
  (folder / "src" / "run.sh").chmod(0o700)
  (folder / "src").chmod(0o700)
  target = tmp_path / "out"
  load_bundle(folder).extract_to(target)

  modes = {
    str(p.relative_to(target)): p.stat().st_mode & 0o777 for p in target.rglob("*")
  }
  assert modes == {
    "manifest.toml": 0o644,
    "src": 0o755,
    "src/main.go": 0o644,
    "src/run.sh": 0o755,
  }


def test_md_extract_writes_files_and_exec_bit(tmp_path: Path):
  bundle = load_bundle(write_md_bundle(tmp_path))
  target = tmp_path / "out"
  bundle.extract_to(target)

  script = target / "bin" / "hello.sh"
  assert (target / "manifest.toml").is_file()
  assert script.is_file()
  assert script.stat().st_mode & 0o111
  assert not (target / "manifest.toml").stat().st_mode & 0o111
  assert "hello from markdown" in script.read_text()


def test_md_app_spec_builds_from_embedded_manifest(tmp_path: Path):
  spec = load_bundle(write_md_bundle(tmp_path)).app_spec()
  assert str(spec.app) == "md-demo"
  assert list(spec.run_units) == ["main"]
  assert spec.volumes["hello"].kind == "app"


@pytest.mark.parametrize(
  ("body", "problem"),
  [
    ("no code blocks here\n", "does not contain any files"),
    ('```sh klso_path="run.sh"\necho hi\n```\n', "missing a manifest.toml"),
    ('```toml klso_path="manifest.toml"\n[app]\n', "unclosed file block"),
    (
      '```toml klso_path="manifest.toml"\nx = 1\n```\n'
      '```sh klso_path="../escape.sh"\nboom\n```\n',
      "traverse up",
    ),
    (
      '```toml klso_path="manifest.toml"\nx = 1\n```\n'
      '```sh klso_path="/etc/passwd"\nboom\n```\n',
      "absolute file paths",
    ),
  ],
)
def test_load_bundle_md_rejects_bad_documents(tmp_path: Path, body: str, problem: str):
  path = write_md_bundle(tmp_path, body=body)
  with pytest.raises(ValueError, match=problem):
    load_bundle(path)


def test_scan_bundles_finds_both_flavors_and_skips_the_rest(tmp_path: Path):
  write_md_bundle(tmp_path)
  folder = tmp_path / "plain.klso"
  folder.mkdir()
  (folder / "manifest.toml").write_text("[app]\nversion = '0.1.0'\n")
  (tmp_path / "no-manifest.klso").mkdir()
  (tmp_path / "unsupported.klso.tar.gz").touch()
  (tmp_path / "README.md").write_text("not a bundle\n")

  found = dict(scan_bundles(tmp_path))

  assert found == {"md-demo": Path("md-demo.klso.md"), "plain": Path("plain.klso")}
  assert dict(scan_bundles(tmp_path / "does-not-exist")) == {}


def test_scan_bundles_prefers_the_folder_flavor(tmp_path: Path):
  write_md_bundle(tmp_path, app_id="both")
  folder = tmp_path / "both.klso"
  folder.mkdir()
  (folder / "manifest.toml").write_text("[app]\nversion = '0.1.0'\n")

  first = {}
  for app_id, rel_path in scan_bundles(tmp_path):
    first.setdefault(app_id, rel_path)

  assert first == {"both": Path("both.klso")}


def test_load_md_bundle_from_catalog(kelso_env):
  write_md_bundle(kelso_env.local_repo)

  result = kelso_env.run("load", "md-demo")
  assert result.returncode == 0, result.stderr

  loaded_dir = kelso_env.run_root / "md-demo" / "app_bundle"
  assert (loaded_dir / "manifest.toml").is_file()
  assert (loaded_dir / "bin" / "hello.sh").stat().st_mode & 0o111


def test_load_md_bundle_by_path_adds_nothing_to_a_repo(kelso_env):
  source = write_md_bundle(kelso_env.root / "elsewhere")

  result = kelso_env.run("load", str(source))
  assert result.returncode == 0, result.stderr

  assert not (kelso_env.local_repo / "md-demo.klso.md").exists()
  assert (kelso_env.run_root / "md-demo" / "app_bundle" / "manifest.toml").is_file()


def test_two_flavors_of_one_id_make_it_ambiguous(kelso_env):
  # ports-demo.klso (a fixture directory) already owns this id.
  write_md_bundle(kelso_env.local_repo, app_id="ports-demo")

  by_id = kelso_env.run("load", "ports-demo")
  assert by_id.returncode == 1
  assert "Multiple bundles found" in by_id.stderr

  (problem,) = diagnose(kelso_env.ctx()).problems
  assert problem.subject == ""
  assert "Multiple bundles found" in problem.message


def test_a_full_path_picks_the_flavor_to_load(kelso_env):
  write_md_bundle(kelso_env.local_repo, app_id="ports-demo")
  md = kelso_env.local_repo / "ports-demo.klso.md"

  result = kelso_env.run("load", str(md))
  assert result.returncode == 0, result.stderr
  loaded = kelso_env.run_root / "ports-demo" / "app_bundle" / "manifest.toml"
  assert "Markdown demo" in loaded.read_text()
  assert not (kelso_env.local_repo / "ports-demo.klso.md").is_symlink()


def test_invalid_md_bundle_fails_load_and_leaves_no_run_dir(kelso_env):
  bad = kelso_env.local_repo / "broken.klso.md"
  bad.write_text("just prose, no files\n")

  result = kelso_env.run("load", "broken")
  assert result.returncode == 1
  assert "does not contain any files" in result.stderr
  assert not (kelso_env.run_root / "broken").exists()


def test_status_md_bundle_by_path(kelso_env):
  source = write_md_bundle(kelso_env.root / "elsewhere")
  result = kelso_env.run("status", str(source), "--all")
  assert result.returncode == 0, result.stderr
  assert "alpine:latest" in result.stdout


@pytest.mark.parametrize("name", ["adguard-pause", "mirror"])
def test_bundled_controls_without_sign_in_are_admin_routes(name):
  bundle = Path(__file__).parent.parent / "apps" / f"net.klso.{name}.klso"
  assert load_bundle(bundle).app_spec().routes["main"].admin


def test_the_immich_bundle_leaves_its_api_open():
  bundle = Path(__file__).parent.parent / "apps" / "net.klso.immich.klso.md"
  sign_in = load_bundle(bundle).app_spec().routes["main"].sign_in

  assert sign_in.browser is None
  assert sign_in.client.open_paths == ("/api/", "/.well-known/immich")
  assert sign_in.client.login_paths == ("/api/auth/login", "/api/shared-links/login")


def test_the_jellyfin_bundle_leaves_its_client_sign_in_open():
  bundle = Path(__file__).parent.parent / "apps" / "net.klso.jellyfin.klso.md"
  sign_in = load_bundle(bundle).app_spec().routes["main"].sign_in

  assert sign_in.browser == SessionBrowserSignIn(
    command="sign-in", accounts_command="accounts"
  )
  assert sign_in.client.open_paths == (
    "/system/info/public",
    "/users/public",
    "/quickconnect/connect",
    "/quickconnect/enabled",
    "/branding/configuration",
    "/branding/splashscreen",
    "/userimage",
    "/items/*/images",
  )
  assert sign_in.client.login_paths == (
    "/users/authenticatebyname",
    "/users/authenticatewithquickconnect",
    "/quickconnect/initiate",
  )


@pytest.fixture
def jellyfin_script(tmp_path):
  bundle = Path(__file__).parent.parent / "apps" / "net.klso.jellyfin.klso.md"
  load_bundle(bundle).extract_to(tmp_path)
  return runpy.run_path(str(tmp_path / "sign_in.py"))


@pytest.mark.parametrize(
  "url, field, port",
  [
    ("https://jelly.example.org", "PublicHttpsPort", 443),
    ("http://192.168.1.10:8096", "PublicHttpPort", 8096),
  ],
)
def test_jellyfin_publishes_the_main_route_once(
  jellyfin_script, monkeypatch, url, field, port
):
  monkeypatch.setenv("JELLYFIN_PublishedServerUrl", url)
  setup = jellyfin_script["ensure_setup"]
  saved = []

  def call(method, path, *, body=None, auth=True):
    if path == "/System/Info/Public":
      return {"StartupWizardCompleted": bool(saved)}
    if path == "/System/Configuration/Network":
      assert auth
      if method == "GET":
        return {"InternalHttpPort": 8096}
      saved.append(body)

  setup.__globals__.update(call=call, ADMIN_USER="admin", ADMIN_PASS="test")
  setup()
  setup()
  assert saved == [
    {
      "InternalHttpPort": 8096,
      "EnableRemoteAccess": True,
      "EnablePublishedServerUriByRequest": False,
      "PublishedServerUriBySubnet": [f"all={url}"],
      field: port,
    }
  ]


@pytest.mark.parametrize(
  "name, answer",
  [
    ("Carol", {"refused": "Carol is disabled in Jellyfin"}),
    ("carol2", {"refused": "Jellyfin has no user named carol2"}),
  ],
)
def test_the_jellyfin_bundle_tells_a_disabled_account_from_none(
  jellyfin_script, name, answer
):
  start = jellyfin_script["start"]
  users = [{"Name": "carol", "Id": "1", "Policy": {"IsDisabled": True}}]
  start.__globals__["call"] = lambda method, path: users

  assert start({"app_session_id": "s", "app_account": name}) == answer
