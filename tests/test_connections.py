import shutil

import pytest
import yaml

APP = "conn-app"

MANIFEST = """\
[app]
version = "1"
network_mode = "open"

[connections]
{connections}

[run.main]
image = "alpine:latest"
cmd   = ["true"]

[run.main.env]
{env}

[run.worker]
image = "alpine:latest"
cmd   = ["true"]
"""


def a_bundle(
  kelso_env,
  *,
  connections: str = 'admin = { kind = "kelso.admin" }',
  env: str = 'SOCK = "${conn.admin.socket}"',
) -> None:
  bundle = kelso_env.local_repo / f"{APP}.klso"
  bundle.mkdir(exist_ok=True)
  (bundle / "manifest.toml").write_text(
    MANIFEST.format(connections=connections, env=env)
  )


def service(kelso_env, unit: str = "main") -> dict:
  compose = (kelso_env.run_root / APP / "compose.yml").read_text()
  return yaml.safe_load(compose)["services"][unit]


def test_kelso_admin_mounts_the_socket_folder_and_says_where(kelso_env):
  a_bundle(kelso_env)
  loaded = kelso_env.run("load", APP, "--accept-danger")
  assert loaded.returncode == 0, loaded.stderr

  main = service(kelso_env)
  by_target = {m["target"]: m for m in main["volumes"]}
  mount = by_target["/run/kelso/conn/admin"]
  assert mount["source"] == str(kelso_env.root / "var" / "conn" / "kelso" / "admin")
  assert mount["bind"] == {"create_host_path": False}
  assert main["environment"]["SOCK"] == "/run/kelso/conn/admin/admin.sock"
  # Only a unit that references a connection is given it.
  assert "/run/kelso/conn" not in str(service(kelso_env, "worker").get("volumes"))

  inspected = kelso_env.run("status", APP, "--all")
  assert "[DANGER]   Host access  admin → kelsod's admin API" in inspected.stdout


def test_a_missing_host_path_blocks_load(kelso_env):
  shutil.rmtree(kelso_env.root / "var" / "conn")
  a_bundle(kelso_env)

  refused = kelso_env.run("load", APP, "--accept-danger")
  assert refused.returncode == 1
  assert "connection admin: kelso.admin needs" in refused.stderr


@pytest.mark.parametrize(
  "kwargs, message",
  [
    (
      {"connections": 'admin = { kind = "nope" }'},
      "Input tag 'nope' found using 'kind' does not match",
    ),
    (
      {"env": 'X = "${conn.other.socket}"'},
      "references ${conn.other.socket}, but no connection 'other' is declared",
    ),
    (
      {"env": 'X = "${conn.admin.address}"'},
      "references ${conn.admin.address}, which is not a known substitution",
    ),
  ],
)
def test_connections_are_checked_against_the_manifest(kelso_env, kwargs, message):
  a_bundle(kelso_env, **kwargs)
  refused = kelso_env.run("load", APP, "--accept-danger")
  assert refused.returncode == 1
  assert message in refused.stderr


def test_a_unit_may_list_a_connection_it_references_no_property_of(kelso_env):
  bundle = kelso_env.local_repo / f"{APP}.klso"
  bundle.mkdir(exist_ok=True)
  (bundle / "manifest.toml").write_text(
    MANIFEST.format(connections='admin = { kind = "kelso.admin" }', env="")
    + 'connections = ["admin"]\n'
  )
  assert kelso_env.run("load", APP, "--accept-danger").returncode == 0
  assert "/run/kelso/conn/admin" in str(service(kelso_env, "worker")["volumes"])
  assert "/run/kelso/conn" not in str(service(kelso_env).get("volumes"))

  (bundle / "manifest.toml").write_text(
    MANIFEST.format(connections="", env="") + 'connections = ["admin"]\n'
  )
  refused = kelso_env.run("load", APP, "--accept-danger")
  assert "connection 'admin' is not declared in [connections]" in refused.stderr


def test_a_mounted_connection_is_a_danger_note(kelso_env):
  from kelso.lib.views import app_view
  from tests.test_api import ctx

  a_bundle(kelso_env)
  assert kelso_env.run("load", APP, "--accept-danger").returncode == 0
  c = ctx()
  access = app_view(c.resolve_app_id(APP), c)["access"]
  assert access[0] == {
    "category": "Host access",
    "level": "danger",
    "summary": "admin → kelsod's admin API: full control of kelso",
    "details": [],
    "source": ["connections", "admin"],
  }
  assert next(x for x in access if x["category"] == "Outbound")["level"] == "caution"


def test_a_reload_asks_again_only_when_the_access_card_changed(kelso_env):
  a_bundle(kelso_env)
  first = kelso_env.run("load", APP)
  assert first.returncode == 2
  assert "conn-app has access marked DANGER (above)" in first.stderr
  assert kelso_env.run("load", APP, "--accept-danger").returncode == 0

  # The same card as what is loaded: it is shown, nothing is asked.
  again = kelso_env.run("load", APP)
  assert again.returncode == 0, again.stderr
  assert again.stdout.startswith("Access Card\n")

  a_bundle(
    kelso_env,
    connections='admin = { kind = "kelso.admin" }\ndocker = { kind = "docker.admin" }',
  )
  changed = kelso_env.run("load", APP)
  assert changed.returncode == 2
  assert changed.stdout.startswith("Access has changed - Access Card\n")
  assert "docker → the docker daemon" in changed.stdout
  assert "conn-app has access marked DANGER (above)" in changed.stderr
