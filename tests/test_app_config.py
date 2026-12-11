import json
from pathlib import Path

import pytest

from kelso.lib.app_config import (
  ConfigSource,
  resolve_config,
  resolve_value,
  unset_config,
)
from kelso.lib.apps import AppID
from kelso.lib.config import load_config_file
from kelso.lib.crypto import NoopCryptoEngine
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.load import _hold_subdomain, generate_missing_config
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStore

BASIC = "net.klso.basic-features"

MANIFEST = b"""
[app]
version = "0.1.0"
network_mode = "open"

[config]
timezone = { default = "UTC" }
admin_user = {}
db_pass = { secret = true, default = "auto" }
smtp_pass = { secret = true, default = "" }

[run.main]
image = "alpine:latest"
routes = { main = { port = "8080" } }
"""


@pytest.fixture
def spec() -> AppSpec:
  return AppSpec.from_bytes(MANIFEST, AppID("io.test.example"), Path("manifest.toml"))


@pytest.fixture
def store(tmp_path) -> AppStore:
  return AppStore.from_path(tmp_path / "app.logtab", NoopCryptoEngine())


def _sources(spec, store):
  return {name: r.source for name, r in resolve_config(spec, store).items()}


def test_with_nothing_stored_every_value_comes_from_the_manifest(spec, store):
  resolved = resolve_config(spec, store)
  assert resolved["timezone"].value == "UTC"
  assert resolved["timezone"].source is ConfigSource.DEFAULT
  assert resolved["smtp_pass"].value == ""
  assert resolved["admin_user"].source is ConfigSource.UNSET
  assert resolved["db_pass"].value is None
  assert resolve_config(spec, None) == resolved


def test_load_stores_only_generated_secrets(spec, store):
  generate_missing_config(spec, store)

  assert store.stored_config("timezone") is None
  assert store.stored_config("smtp_pass") is None
  sources = _sources(spec, store)
  assert sources["db_pass"] is ConfigSource.GENERATED
  assert sources["timezone"] is ConfigSource.DEFAULT


def test_a_value_the_operator_set_wins_over_the_default(spec, store):
  store.set_config("timezone", False, "UTC")
  resolved = resolve_value(spec, store, "timezone")
  assert (resolved.value, resolved.source) == ("UTC", ConfigSource.SET)


def test_a_stored_value_of_the_wrong_kind_falls_back_and_says_why(spec, store):
  store.set_config("timezone", True, "UTC")
  resolved = resolve_value(spec, store, "timezone")
  assert (resolved.value, resolved.source) == ("UTC", ConfigSource.DEFAULT)
  assert "expected secret=False" in (resolved.problem or "")


def test_a_bad_run_group_falls_back_to_the_manifests(spec, store):
  store.set_config("run_group", False, "sometime")
  resolved = resolve_value(spec, store, "run_group")
  assert resolved.value == "app"
  assert resolved.problem


def test_unset_goes_back_to_the_default(spec, store):
  store.set_config("timezone", False, "Europe/Oslo")
  assert unset_config(spec, store, "timezone") is True
  assert resolve_value(spec, store, "timezone").source is ConfigSource.DEFAULT
  assert unset_config(spec, store, "timezone") is False


@pytest.mark.parametrize(
  ("name", "says"),
  [("db_pass", "kelso generated"), ("admin_user", "no default"), ("nope", "No config")],
)
def test_unset_refuses_what_has_no_default_to_go_back_to(spec, store, name, says):
  store.set_config("admin_user", False, "alice")
  with pytest.raises(ValueError, match=says):
    unset_config(spec, store, name)
  assert store.stored_config("admin_user") is not None


def test_subdomain_is_held_while_a_route_is_published(spec, store):
  _hold_subdomain(spec, store)
  assert store.stored_config("subdomain") is None

  store.set_route_assignment("main", ["web"])
  _hold_subdomain(spec, store)
  held = resolve_value(spec, store, "subdomain")
  assert (held.value, held.source) == ("example", ConfigSource.PUBLISHED)

  store.set_route_assignment("main", [])
  _hold_subdomain(spec, store)
  assert resolve_value(spec, store, "subdomain").source is ConfigSource.DEFAULT


def test_subdomain_the_operator_set_is_never_released(spec, store):
  store.set_config("subdomain", False, "mine")
  _hold_subdomain(spec, store)
  assert resolve_value(spec, store, "subdomain").source is ConfigSource.SET


def _ctx(kelso_env) -> KelsoCtx:
  return KelsoCtx(load_config_file(kelso_env.config))


def test_a_new_default_in_the_manifest_arrives_on_reload(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  manifest = kelso_env.local_repo / f"{BASIC}.klso" / "manifest.toml"
  manifest.write_text(
    manifest.read_text().replace('default = "info"', 'default = "debug"')
  )
  assert kelso_env.run("load", BASIC).returncode == 0

  listed = kelso_env.run("config", BASIC, "log_level")
  assert listed.stdout == "debug\n"


def test_config_lists_where_each_value_comes_from(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0

  listed = kelso_env.run("config", BASIC).stdout
  assert "from" in listed
  rows = {line.split()[0]: line.split() for line in listed.splitlines() if line}
  assert rows["admin_user"][2] == "you"
  assert rows["admin_pass"][2] == "kelso"
  assert rows["log_level"][1:3] == ["info", "default"]

  fields = json.loads(kelso_env.run("config", BASIC, "--json").stdout)["fields"]
  by_name = {f["name"]: f for f in fields}
  assert by_name["admin_user"]["source"] == "set"
  assert by_name["admin_user"]["can_unset"] is False
  assert by_name["log_level"]["source"] == "default"


def test_config_unset_puts_a_value_back_to_the_default(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "log_level=warn").returncode == 0

  unset = kelso_env.run("config", BASIC, "--unset", "log_level")
  assert unset.returncode == 0, unset.stderr
  assert unset.stdout.startswith("Unset log_level\n")
  assert kelso_env.run("config", BASIC, "log_level").stdout == "info\n"
  store = _ctx(kelso_env).app_store(BASIC)
  assert (
    resolve_value(
      _ctx(kelso_env).require_loaded_spec(AppID(BASIC)), store, "log_level"
    ).source
    is ConfigSource.DEFAULT
  )


def test_config_unset_refuses_a_generated_secret(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  refused = kelso_env.run("config", BASIC, "--unset", "admin_pass")
  assert refused.returncode != 0
  assert "kelso generated" in refused.stderr


def test_config_response_can_unset(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "log_level=warn").returncode == 0
  body = json.dumps({"values": {}, "unset": ["log_level"]})
  assert kelso_env.run("config", BASIC, "--json-response", input=body).returncode == 0
  assert kelso_env.run("config", BASIC, "log_level").stdout == "info\n"
