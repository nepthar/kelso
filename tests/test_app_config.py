import json
from pathlib import Path

import pytest

from kelso.lib.access import access_card
from kelso.lib.app_config import (
  ConfigSource,
  resolve_config,
  resolve_value,
  unset_config,
)
from kelso.lib.apps import AppID
from kelso.lib.config import load_config_file
from kelso.lib.configflow import ConfigResponse
from kelso.lib.crypto import FernetCryptoEngine, MissingKeyEngine
from kelso.lib.kelso import KelsoCtx
from kelso.lib.logtab import LogTab
from kelso.lib.observations import changes_since_start
from kelso.lib.recovery import write_seed
from kelso.lib.run_layout import load_run_data
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStateReader, AppStateWriter
from kelso.lib.views import config_status
from kelso.operations.config import apply_app_config
from kelso.operations.load import _hold_subdomain, generate_missing_config
from tests.conftest import NoopCryptoEngine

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
def store(tmp_path, state_lock) -> AppStateWriter:
  return AppStateWriter(LogTab(tmp_path / "app.logtab"), NoopCryptoEngine(), state_lock)


def _sources(spec, store):
  return {name: r.source for name, r in resolve_config(spec, store).items()}


def test_with_nothing_stored_every_value_comes_from_the_manifest(spec, store):
  resolved = resolve_config(spec, store)
  assert resolved["timezone"].value == "UTC"
  assert resolved["timezone"].source is ConfigSource.DEFAULT
  assert resolved["smtp_pass"].value == ""
  assert resolved["admin_user"].source is ConfigSource.MISSING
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


def test_a_run_group_no_longer_valid_falls_back_but_is_not_ready(spec, store):
  store.set_config("admin_user", False, "alice")
  assert config_status(spec, store) == "ready"
  store.set_config("run_group", False, "sometime")
  resolved = resolve_value(spec, store, "run_group")
  assert resolved.value == "app"
  assert resolved.problem
  assert config_status(spec, store) == "missing"


@pytest.mark.parametrize(
  ("engine", "says"),
  [(FernetCryptoEngine("other"), "another key"), (MissingKeyEngine("k"), "rekey")],
)
def test_a_secret_that_cannot_be_decrypted_is_a_problem_not_a_crash(
  spec, tmp_path, engine, says, state_lock
):
  path = tmp_path / "app.logtab"
  table = LogTab(path)
  writer = AppStateWriter(table, FernetCryptoEngine("mine"), state_lock)
  writer.set_config("admin_user", False, "alice")
  generate_missing_config(spec, writer)
  made = writer.stored_config("db_pass")

  reader = AppStateReader(table, engine)
  resolved = resolve_value(spec, reader, "db_pass")
  assert resolved.value is None
  assert says in (resolved.problem or "")
  values = resolve_config(spec, reader)
  assert values["db_pass"] == resolved
  assert values["admin_user"].value == "alice"
  assert config_status(spec, reader) == "missing"
  generate_missing_config(spec, AppStateWriter(table, engine, state_lock))
  assert writer.stored_config("db_pass") == made


def test_unset_goes_back_to_the_default(spec, store, tmp_path):
  store.set_config("timezone", False, "Europe/Oslo")
  assert unset_config(spec, store, "timezone") is True
  assert resolve_value(spec, store, "timezone").source is ConfigSource.DEFAULT
  assert unset_config(spec, store, "timezone") is False

  path = tmp_path / "app.logtab"
  last = path.read_text().splitlines()[-1].split("\t")
  assert last[1:3] == ["del", "config/timezone"]
  LogTab(path).compact()
  assert "config/timezone" not in path.read_text()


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
  _hold_subdomain(spec, store, published=False)
  assert store.stored_config("subdomain") is None

  _hold_subdomain(spec, store, published=True)
  held = resolve_value(spec, store, "subdomain")
  assert (held.value, held.source) == ("example", ConfigSource.PUBLISHED)

  _hold_subdomain(spec, store, published=False)
  assert resolve_value(spec, store, "subdomain").source is ConfigSource.DEFAULT


def test_unsetting_a_held_subdomain_marks_routes_pending(spec, store, tmp_path):
  _hold_subdomain(spec, store, published=True)
  store.set_meta("started_at", "now")
  assert unset_config(spec, store, "subdomain") is True
  assert changes_since_start(tmp_path / "app.logtab").routes


def test_subdomain_the_operator_set_is_never_released(spec, store):
  store.set_config("subdomain", False, "mine")
  _hold_subdomain(spec, store, published=False)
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
  assert refused.returncode == 2
  assert "kelso generated" in refused.stderr


def test_config_response_can_unset(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "log_level=warn").returncode == 0
  body = json.dumps({"values": {}, "unset": ["log_level"]})
  assert kelso_env.run("config", BASIC, "--json-response", input=body).returncode == 0
  assert kelso_env.run("config", BASIC, "log_level").stdout == "info\n"


def test_the_access_card_survives_a_secret_under_another_key(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  ctx = _ctx(kelso_env)
  ctx.config.master_key = "not the key it was made under"
  spec = ctx.require_loaded_spec(AppID(BASIC))
  assert access_card(spec, ctx)
  assert config_status(spec, ctx.app_store(BASIC)) == "missing"


def test_naming_a_value_on_the_command_line_pins_it(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  pinned = kelso_env.run("config", BASIC, "log_level=info")
  assert pinned.stdout.startswith("Set log_level\n")
  spec = _ctx(kelso_env).require_loaded_spec(AppID(BASIC))
  store = _ctx(kelso_env).app_store(BASIC)
  assert resolve_value(spec, store, "log_level").source is ConfigSource.SET
  again = kelso_env.run("config", BASIC, "log_level=info")
  assert again.stdout.startswith("No changes\n")


def test_a_form_sending_back_what_it_showed_pins_nothing(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  ctx = _ctx(kelso_env)
  spec = ctx.require_loaded_spec(AppID(BASIC))
  shown = ConfigResponse(values={"log_level": "info", "run_group": "app"})
  assert apply_app_config(spec, shown, ctx) == []
  assert ctx.app_store(BASIC).stored_config("log_level") is None


def test_start_refuses_a_secret_under_another_key(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0
  ctx = _ctx(kelso_env)
  ctx.config.master_key = "not the key it was made under"
  run_data = load_run_data(ctx.require_loaded_spec(AppID(BASIC)), ctx)
  problems = [issue.problem for issue in run_data.start_blockers]
  assert any("admin_pass could not be decrypted" in p for p in problems)


def _rekey_host(kelso_env) -> None:
  write_seed(kelso_env.root / "conf" / "master.key", bytes(range(100, 116)))


def test_a_secret_under_another_key_loads_but_does_not_start(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0
  logtab = kelso_env.app_logtab(BASIC)
  secret_lines = [ln for ln in logtab.read_text().splitlines() if "admin_pass" in ln]
  _rekey_host(kelso_env)

  loaded = kelso_env.run("load", BASIC)
  assert loaded.returncode == 0, loaded.stderr
  assert [
    ln for ln in logtab.read_text().splitlines() if "admin_pass" in ln
  ] == secret_lines

  started = kelso_env.run("start", BASIC)
  assert started.returncode != 0
  assert "admin_pass could not be decrypted" in started.stderr
  assert f"kelso config {BASIC} admin_pass=-" in started.stderr
  assert kelso_env.run("ps", "-a").returncode == 0


@pytest.mark.parametrize(
  "args",
  [
    ["--unset", "admin_pass"],
    ["--unset", "admin_user"],
    ["--unset", "nope"],
    ["log_level=warn", "--unset", "log_level"],
    ["nope=1"],
    ["admin_pass=hunter2"],
  ],
)
def test_config_refusals_exit_2_and_change_nothing(kelso_env, args):
  assert kelso_env.run("load", BASIC).returncode == 0
  before = kelso_env.app_logtab(BASIC).read_text()
  assert kelso_env.run("config", BASIC, *args).returncode == 2
  assert kelso_env.app_logtab(BASIC).read_text() == before


def test_unsetting_a_running_apps_config_shows_restart_pending(kelso_env):
  assert kelso_env.run("load", BASIC).returncode == 0
  assert kelso_env.run("config", BASIC, "admin_user=alice").returncode == 0
  assert kelso_env.run("config", BASIC, "log_level=warn").returncode == 0
  assert kelso_env.run("start", BASIC).returncode == 0
  assert not changes_since_start(kelso_env.app_logtab(BASIC)).any
  assert "restart" not in kelso_env.run("ps").stdout

  assert kelso_env.run("config", BASIC, "--unset", "log_level").returncode == 0
  assert changes_since_start(kelso_env.app_logtab(BASIC)).config
  assert "restart" in kelso_env.run("ps").stdout
