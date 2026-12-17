import pytest
from pydantic import ValidationError

from kelso.lib.manifest import ConfigError, VolumeEntry
from kelso.lib.options import APP_OPTIONS
from kelso.lib.spec import (
  KELSO_APP_ID_LABEL,
  KELSO_RUN_UNIT_LABEL,
  KELSO_VERSION_LABEL,
)
from tests.conftest import spec_of


def test_a_minimal_manifest_fills_in_every_default(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1.2.3"
network_mode = "open"

[run.main]
image = "alpine:latest"
""",
  )

  assert spec.app == "demo"
  assert spec.network_mode == "open"
  assert spec.routes == {}
  assert {name: (c.default, c.section) for name, c in spec.config.items()} == {
    "subdomain": ("demo", "option"),
    "run_group": ("app", "option"),
  }
  assert spec.volumes == {}
  assert spec.commands == {}

  main = spec.run_units["main"]
  assert list(spec.run_units) == ["main"]
  assert main.image == "alpine:latest"
  assert main.hostname == "main"
  assert main.command is None
  assert main.restart == "yes"
  assert main.volumes == {}
  assert main.routes == {}

  assert main.environment == {
    "KLSO_ID": "demo",
    "KLSO_VERSION": "1.2.3",
    "KLSO_RUN_UNIT": "main",
  }
  assert main.labels == {
    KELSO_APP_ID_LABEL: "demo",
    KELSO_VERSION_LABEL: "1.2.3",
    KELSO_RUN_UNIT_LABEL: "main",
  }


def test_config_stays_as_placeholders_on_the_spec(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[config]
admin_user = { desc = "who administers this" }
admin_pass = { secret = true }
mongo_pass = { secret = true, default = "auto" }
port = { default = "8080" }

[run.main]
image = "alpine"
env = { USER = "${admin_user}", PASS = "${admin_pass}", PORT = "${port}", PLAIN = "literal" }
""",
  )

  admin_user = spec.config["admin_user"]
  assert admin_user.desc == "who administers this"
  assert admin_user.secret is False
  assert admin_user.default is None
  assert admin_user.has_default() is False
  assert admin_user.env_name() == "__KELSO_CONFIG__admin_user"

  assert spec.config["port"].has_default() is True
  assert spec.config["admin_pass"].secret is True
  assert spec.config["mongo_pass"].default == "auto"
  assert spec.config["mongo_pass"].has_default() is False

  env = spec.run_units["main"].environment
  assert env["USER"] == "${admin_user}"
  assert env["PASS"] == "${admin_pass}"
  assert env["PORT"] == "${port}"
  assert env["PLAIN"] == "literal"


def test_undeclared_env_reference_is_refused(tmp_path):
  with pytest.raises(
    ConfigError, match="UNKNOWN references \\$\\{nope\\}, which is not declared"
  ):
    spec_of(
      tmp_path,
      """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
env = { UNKNOWN = "${nope}" }
""",
    )


def test_adv_config_declares_the_same_values_but_marked_advanced(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[config]
admin_user = {}

[adv_config]
log_level = { default = "info", desc = "internal log verbosity" }
debug_key = { secret = true }

[run.main]
image = "alpine"
env = { USER = "${admin_user}", LEVEL = "${log_level}" }
""",
  )

  assert {"admin_user", "log_level", "debug_key"} <= set(spec.config)
  assert spec.config["admin_user"].section == "config"
  assert spec.config["log_level"].section == "advanced"
  assert spec.config["log_level"].default == "info"
  assert spec.config["log_level"].desc == "internal log verbosity"
  assert spec.config["debug_key"].secret is True

  assert spec.run_units["main"].environment["LEVEL"] == "${log_level}"


def test_a_manifest_can_shadow_an_app_option_and_make_it_required(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[config]
subdomain = { desc = "Pick one" }

[run.main]
image = "alpine"
env = { ORDER = "${run_group}" }
""",
  )

  subdomain = spec.config["subdomain"]
  assert (subdomain.section, subdomain.default, subdomain.desc) == (
    "config",
    None,
    "Pick one",
  )
  assert spec.config["run_group"].section == "option"
  assert spec.run_units["main"].environment["ORDER"] == "${run_group}"


@pytest.mark.parametrize(
  ("entry", "desc"),
  [
    ('{ default = "x" }', APP_OPTIONS["subdomain"].desc),
    ('{ default = "x", desc = "Ours" }', "Ours"),
  ],
)
def test_a_shadowed_app_option_keeps_its_description_unless_given_one(
  tmp_path, entry, desc
):
  spec = spec_of(
    tmp_path,
    f"""\
[app]
version = "1"
network_mode = "open"

[adv_config]
subdomain = {entry}

[run.main]
image = "alpine"
""",
  )

  assert spec.config["subdomain"].desc == desc


@pytest.mark.parametrize(
  ("entry", "error"),
  [
    ('run_group = { default = "network" }', r"set on \[app\]"),
    ('subdomain = { default = "a.b" }', "no periods"),
    ("subdomain = { secret = true }", "cannot be secret"),
  ],
)
def test_a_shadowed_app_option_is_still_checked(tmp_path, entry, error):
  with pytest.raises(ConfigError, match=error):
    spec_of(
      tmp_path,
      f"""\
[app]
version = "1"
network_mode = "open"

[adv_config]
{entry}

[run.main]
image = "alpine"
""",
    )


def test_app_url_must_be_http(tmp_path):
  with pytest.raises(ConfigError, match="must start with https://"):
    spec_of(
      tmp_path,
      """\
[app]
version = "1"
url = "javascript:alert(1)"
network_mode = "open"

[run.main]
image = "alpine"
""",
    )


def test_a_name_in_both_config_sections_is_refused(tmp_path):
  with pytest.raises(ConfigError, match="already declared in \\[config\\]"):
    spec_of(
      tmp_path,
      """\
[app]
version = "1"
network_mode = "open"

[config]
log_level = { default = "info" }

[adv_config]
log_level = { default = "debug" }

[run.main]
image = "alpine"
""",
    )


def test_volumes_resolve_by_kind_and_app_volumes_are_forced_readonly(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[volumes]
bin        = { kind = "app", src = "scripts", desc = "shipped scripts" }
app_config = { kind = "data" }
cache      = { kind = "temp" }
media      = { kind = "bulk", readonly = true }
hostvol    = { kind = "host" }

[run.main]
image = "alpine"
volumes = { bin = "/opt/bin", app_config = "/config", media = "/media" }
""",
  )

  assert spec.volumes["bin"].readonly is True
  assert spec.volumes["bin"].src == "scripts"
  assert spec.volumes["bin"].desc == "shipped scripts"
  assert spec.volumes["bin"].run_rel_path == "./volumes/app/bin"

  assert spec.volumes["app_config"].readonly is False
  assert spec.volumes["app_config"].run_rel_path == "./volumes/data/app_config"
  assert spec.volumes["cache"].run_rel_path == "./volumes/temp/cache"
  assert spec.volumes["media"].readonly is True
  assert spec.volumes["hostvol"].run_rel_path == "./volumes/host/hostvol"

  assert set(spec.volumes) == {"bin", "app_config", "cache", "media", "hostvol"}

  mounts = spec.run_units["main"].volumes
  assert set(mounts) == {"bin", "app_config", "media"}
  assert mounts["app_config"].guest_path == "/config"
  assert mounts["app_config"].readonly is False
  assert mounts["bin"].guest_path == "/opt/bin"
  assert mounts["bin"].readonly is True


def test_port_strings_become_routes(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine"

[run.main.routes]
main   = { port = "8080" }
admin  = { port = "9000:80" }
secure = { port = "8443", scheme = "https" }

[run.main.ports]
dns    = { port = "53/udp" }
""",
  )

  primary = spec.routes["main"]
  assert primary.host_port == -1
  assert primary.needs_allocation is True
  assert primary.container_port == 8080
  assert primary.admin is False
  assert primary.scheme == "http"
  assert primary.run_unit_name == "main"

  admin = spec.routes["admin"]
  assert (admin.host_port, admin.container_port) == (9000, 80)
  assert admin.needs_allocation is False
  assert admin.admin is False

  assert spec.ports["dns"].container_port == 53
  assert spec.ports["dns"].proto == "udp"
  assert spec.routes["secure"].scheme == "https"

  assert primary.subdomain("photos") == "photos"
  assert spec.routes["secure"].subdomain("photos") == "secure-photos"


def test_multiple_run_units_share_one_route_namespace(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "2"
main = "web"
network_mode = "open"

[adv_config]
subdomain = { default = "demo" }

[run.web]
image = "nginx:1.27"

[run.web.routes]
main = { port = "80" }

[run.db]
image = "postgres:16"
cmd = ["postgres", "-c", "max_connections=50"]
restart = "no"
env = { POSTGRES_DB = "app" }
""",
  )

  assert set(spec.run_units) == {"web", "db"}

  assert set(spec.routes) == {"main"}
  assert spec.routes["main"].run_unit_name == "web"

  db = spec.run_units["db"]
  assert db.command == ("postgres", "-c", "max_connections=50")
  assert db.restart == "no"
  assert db.routes == {}
  assert db.environment["KLSO_RUN_UNIT"] == "db"
  assert db.environment["POSTGRES_DB"] == "app"
  assert db.labels[KELSO_RUN_UNIT_LABEL] == "db"


def test_commands_resolve_onto_the_spec(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"

[run.worker]
image = "alpine"

[commands.reset]
cmd = "python manage.py reset"
desc = "Reset the admin password"

[commands.reindex]
cmd = "python manage.py reindex"
run_unit = "worker"
desc = "Rebuild the search index"
""",
  )

  reset = spec.commands["reset"]
  assert reset.run_unit == "main"
  assert reset.desc == "Reset the admin password"
  assert reset.cmd == "python manage.py reset"

  reindex = spec.commands["reindex"]
  assert reindex.run_unit == "worker"
  assert reindex.cmd == "python manage.py reindex"


def test_a_command_is_a_string(tmp_path):
  with pytest.raises(ConfigError, match="cmd"):
    spec_of(
      tmp_path,
      """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"

[commands.reindex]
cmd = ["python", "manage.py", "reindex"]
""",
    )


def test_command_targeting_unknown_run_unit_is_rejected(tmp_path):
  with pytest.raises(ConfigError, match="run_unit 'missing' is not declared"):
    spec_of(
      tmp_path,
      """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"

[commands.bad]
cmd = "true"
run_unit = "missing"
""",
    )


@pytest.mark.parametrize(
  "src", ["/etc", "../x", "a/../../x", "a/../b", "./a", "a//b", "a/", "", "a\\..\\b"]
)
def test_app_volume_src_outside_the_bundle_is_refused(src):
  with pytest.raises(ValidationError, match="inside the bundle"):
    VolumeEntry(kind="app", src=src)


def test_app_volume_src_may_be_a_nested_path():
  assert VolumeEntry(kind="app", src="conf/app.toml").src == "conf/app.toml"


PORT_TYPE_MANIFEST = """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"

[run.main.ports]
metrics = {{ port = "{port}", type = "{type}" }}
"""


def test_a_port_may_say_it_speaks_prometheus(tmp_path):
  spec = spec_of(tmp_path, PORT_TYPE_MANIFEST.format(port="9090", type="prometheus"))

  assert spec.ports["metrics"].type == "prometheus"
  assert spec.ports["metrics"].container_port == 9090


@pytest.mark.parametrize(
  ("port", "type", "error"),
  [("9090", "statsd", "prometheus"), ("9090/udp", "prometheus", "is TCP")],
)
def test_a_port_type_is_refused_unless_prometheus_on_tcp(tmp_path, port, type, error):
  with pytest.raises(ConfigError, match=error):
    spec_of(tmp_path, PORT_TYPE_MANIFEST.format(port=port, type=type))


def test_an_app_has_one_prometheus_port_at_most(tmp_path):
  two = PORT_TYPE_MANIFEST.format(port="9090", type="prometheus") + (
    'more = { port = "9091", type = "prometheus" }\n'
  )
  with pytest.raises(ConfigError, match="one prometheus port at most"):
    spec_of(tmp_path, two)


_MAIN = '[run.main]\nimage = "alpine"\n'
_BUILD = '[run.build]\nimage = "alpine"\nstartup_await = true\n'


@pytest.mark.parametrize(
  "units, error",
  [
    (_MAIN + _BUILD, None),
    (_MAIN + _BUILD + 'restart = "no"\n', None),
    (_MAIN + _BUILD + 'restart = "yes"\n', 'remove restart = "yes"'),
    (_MAIN + _BUILD + _BUILD.replace("build", "b"), "an app awaits one unit at most"),
    (_MAIN + "startup_await = true\n", "not the main unit itself"),
  ],
  ids=["await", "restart no", "restart yes", "two", "main"],
)
def test_one_unit_other_than_main_may_be_awaited(tmp_path, units, error):
  text = '[app]\nversion = "1"\nnetwork_mode = "open"\n\n' + units
  if error is None:
    spec = spec_of(tmp_path, text)
    assert spec.awaited_unit == "build"
    assert spec.run_units["build"].restart == "no"
    assert "build" in spec.one_shots
  else:
    with pytest.raises(ConfigError, match=error):
      spec_of(tmp_path, text)
