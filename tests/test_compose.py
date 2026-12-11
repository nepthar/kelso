import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from kelso.lib import kproxy
from kelso.lib.apps import AppID
from kelso.lib.config import PLACEHOLDER_DOMAIN
from kelso.lib.manifest import ConfigError, parse_manifest
from kelso.lib.run_layout import (
  LOCALTIME_PATH,
  AppRunData,
  AssignedPort,
  AssignedRoute,
  ConfigIssue,
  ConfigValue,
  Restricted,
  _host_mounts,
  _route_urls,
  command_argv,
  make_compose_dict,
)
from kelso.lib.spec import KELSO_SUBDOMAIN_LABEL, AppConfig, AppSpec
from tests.conftest import spec_of


def _localtime_mount() -> dict:
  return {
    "type": "bind",
    "source": LOCALTIME_PATH,
    "target": LOCALTIME_PATH,
    "read_only": True,
    "bind": {"create_host_path": False},
  }


def run_data(
  spec: AppSpec,
  *,
  app_domain: str | None = None,
  domain: str = "home.example",
  host_ports: dict[str, int] | None = None,
  config_values: dict[str, ConfigValue] | None = None,
  host_mounts: tuple[dict, ...] = (),
  issues: tuple[ConfigIssue, ...] = (),
  assignments: dict[str, list[str]] | None = None,
) -> AppRunData:
  host_ports = host_ports or {}
  if assignments is None:
    assignments = {
      name: ["web"] for name, route in spec.routes.items() if not route.admin
    }
  routes = {
    name: AssignedRoute(
      name=name,
      subdomain=route.subdomain(spec.config["subdomain"].default),
      run_unit_name=route.run_unit_name,
      host_port=host_ports.get(name, route.host_port),
      container_port=route.container_port,
      scheme=route.scheme,
      providers=tuple(assignments.get(name, ())),
    )
    for name, route in spec.routes.items()
  }
  config = type(
    "Cfg",
    (),
    {
      "provider_domain": lambda self, tag: (
        domain if tag and tag != "none" else PLACEHOLDER_DOMAIN
      )
    },
  )()
  return AppRunData(
    app=spec.app,
    run_path=Path("/kelso/run") / spec.app,
    app_domain=app_domain,
    volume_links={},
    config_values=config_values or {},
    routes=routes,
    route_urls=_route_urls(routes, config),
    host_mounts=host_mounts,
    issues=issues,
    network_mode=spec.network_mode,
    ports={
      name: AssignedPort(
        name=name,
        run_unit_name=port.run_unit_name,
        host_port=host_ports.get(name, port.host_port),
        container_port=port.container_port,
        proto=port.proto,
        type=port.type,
      )
      for name, port in spec.ports.items()
    },
  )


# --- compose generation ----------------------------------------------------


def test_a_minimal_spec_becomes_a_minimal_compose_file(tmp_path):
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

  compose = make_compose_dict(spec, run_data(spec))

  assert compose == {
    "name": "demo",
    "services": {
      "main": {
        "image": "alpine:latest",
        "hostname": "main",
        "restart": "on-failure",
        "logging": {
          "driver": "json-file",
          "options": {"max-size": "10m", "max-file": "3"},
        },
        "security_opt": ["no-new-privileges:true"],
        "labels": {
          "kelso.app_id": "demo",
          "kelso.version": "1.2.3",
          "kelso.run_unit": "main",
        },
        "environment": {
          "KLSO_ID": "demo",
          "KLSO_VERSION": "1.2.3",
          "KLSO_RUN_UNIT": "main",
        },
      }
    },
  }


def test_the_project_name_is_the_app_id_made_compose_safe(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
""",
    app_id="io.p2net.Basic-Features",
  )

  compose = make_compose_dict(spec, run_data(spec))

  assert compose["name"] == "io_p2net_basic-features"


def test_volumes_become_relative_bind_mounts(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[volumes]
bin        = { kind = "app" }
app_config = { kind = "data" }

[run.main]
image = "alpine"
volumes = { bin = "/opt/bin", app_config = "/config" }
""",
  )

  service = make_compose_dict(spec, run_data(spec))["services"]["main"]

  # Relative to the compose file, so the run dir stays movable. `app` volumes
  # are read-only. create_host_path keeps docker from creating a missing source.
  assert service["volumes"] == [
    {
      "type": "bind",
      "source": "./volumes/app/bin",
      "target": "/opt/bin",
      "read_only": True,
      "bind": {"create_host_path": False},
    },
    {
      "type": "bind",
      "source": "./volumes/data/app_config",
      "target": "/config",
      "bind": {"create_host_path": False},
    },
  ]
  assert "KLSO_VOLUMES" not in service["environment"]


def test_routes_become_published_ports(tmp_path):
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
main  = { port = "8080" }
admin = { port = "9000:80" }

[run.main.ports]
dns   = { port = "53/udp" }
""",
  )

  data = run_data(spec, host_ports={"main": 41000, "dns": 41001})
  service = make_compose_dict(spec, data)["services"]["main"]

  assert service["ports"] == ["41000:8080", "9000:80", "41001:53/udp"]
  assert "KLSO_ROUTES" not in service["environment"]


@pytest.mark.parametrize(
  ("address", "published"),
  [("100.64.1.2", "100.64.1.2:41000:8080"), ("fd7a::2", "[fd7a::2]:41000:8080")],
)
def test_route_ports_are_published_only_on_the_route_address(
  tmp_path, address, published
):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"

[run.main.routes]
main = { port = "8080" }

[run.main.ports]
dns  = { port = "53/udp" }
""",
  )

  data = replace(
    run_data(spec, host_ports={"main": 41000, "dns": 41001}), route_binds=(address,)
  )
  service = make_compose_dict(spec, data)["services"]["main"]

  assert service["ports"] == [published, "41001:53/udp"]


def test_kelso_mounts_land_after_the_bundles_own_and_outside_bundle_volumes(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[volumes]
app_config = { kind = "data" }

[run.main]
image = "alpine"
volumes = { app_config = "/config" }
env = { VOLS = "${klso.volumes}" }
""",
  )

  data = run_data(spec, host_mounts=(_localtime_mount(),))
  service = make_compose_dict(spec, data)["services"]["main"]

  assert service["volumes"] == [
    {
      "type": "bind",
      "source": "./volumes/data/app_config",
      "target": "/config",
      "bind": {"create_host_path": False},
    },
    _localtime_mount(),
  ]
  assert service["environment"]["VOLS"] == "app_config:/config"


def test_a_unit_with_no_volumes_of_its_own_still_gets_the_kelso_mounts(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
""",
  )

  data = run_data(spec, host_mounts=(_localtime_mount(),))
  service = make_compose_dict(spec, data)["services"]["main"]

  assert service["volumes"] == [_localtime_mount()]
  assert "KLSO_VOLUMES" not in service["environment"]


def test_the_host_clock_is_mounted_read_only_when_the_host_has_one():
  if Path(LOCALTIME_PATH).exists():
    assert _host_mounts() == (_localtime_mount(),)
  else:
    # A mount docker cannot satisfy would fail every container at start.
    assert _host_mounts() == ()


def test_a_command_is_published_to_the_container_too(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
cmd = ["/bin/sh", "-c", "exec sleep 1"]
""",
  )

  service = make_compose_dict(spec, run_data(spec))["services"]["main"]

  assert service["command"] == ["/bin/sh", "-c", "exec sleep 1"]
  assert "KLSO_CMD" not in service["environment"]


def test_compose_passthrough_lands_verbatim_in_the_service(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "redis:7"

[run.main.compose.ulimits.nofile]
soft = 10032
hard = 10032

[run.side]
image = "alpine"
compose = { stop_grace_period = "30s" }
""",
  )

  services = make_compose_dict(spec, run_data(spec))["services"]

  assert services["main"]["ulimits"] == {"nofile": {"soft": 10032, "hard": 10032}}
  assert services["side"]["stop_grace_period"] == "30s"


LIMITED = """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "redis:7"
%s

[run.side]
image = "alpine"
"""


def test_a_units_limits_reach_its_service_and_no_other(tmp_path):
  spec = spec_of(tmp_path, LIMITED % 'mem_limit = "256m"\ncpus = 0.5')

  services = make_compose_dict(spec, run_data(spec))["services"]

  assert (services["main"]["mem_limit"], services["main"]["cpus"]) == ("256m", 0.5)
  assert not {"mem_limit", "cpus"} & services["side"].keys()


@pytest.mark.parametrize(
  "line", ['mem_limit = "lots"', 'mem_limit = "0m"', "cpus = 0", 'cpus = "half"']
)
def test_a_limit_docker_would_not_take_is_refused(line):
  with pytest.raises(ConfigError, match="mem_limit|cpus"):
    parse_manifest((LIMITED % line).encode(), AppID("limited"), Path("m.toml"))


def test_limits_set_as_compose_options_are_pointed_at_the_fields():
  manifest = LIMITED % 'compose = { mem_limit = "256m", cpus = 1 }'
  with pytest.raises(ConfigError, match="kelso manages these.*cpus, mem_limit"):
    parse_manifest(manifest.encode(), AppID("limited"), Path("m.toml"))


def test_a_dollar_in_cmd_reaches_the_container(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
cmd   = ["/bin/sh", "-c", "echo $MESSAGE"]
""",
  )

  services = make_compose_dict(spec, run_data(spec))["services"]

  # `$$` is compose's literal dollar, so the shell sees `$MESSAGE`.
  assert services["main"]["command"] == ["/bin/sh", "-c", "echo $$MESSAGE"]


def test_a_healthcheck_is_the_command_with_kelsos_timing(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image       = "nginx:alpine"
healthcheck = 'test -n "$PORT"'

[run.db]
image       = "mongo:8"
healthcheck = ["mongosh", "--eval", "db.adminCommand('ping')"]

[run.plain]
image = "alpine"
""",
  )

  services = make_compose_dict(spec, run_data(spec))["services"]

  assert services["main"]["healthcheck"] == {
    # In the unit's shell, with `$` escaped so compose leaves it for the shell.
    "test": ["CMD", "/bin/sh", "-c", 'test -n "$$PORT"'],
    "interval": "60s",
    "start_period": "2m",
    "start_interval": "5s",
  }
  assert services["db"]["healthcheck"]["test"] == [
    "CMD",
    "mongosh",
    "--eval",
    "db.adminCommand('ping')",
  ]
  # Without one, the image's own healthcheck is left to apply.
  assert "healthcheck" not in services["plain"]


def test_container_log_rotation_defaults_on_and_is_overridable(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"

[run.side]
image = "alpine"
compose = { logging = { driver = "journald" } }
""",
  )

  services = make_compose_dict(spec, run_data(spec))["services"]

  assert services["main"]["logging"] == {
    "driver": "json-file",
    "options": {"max-size": "10m", "max-file": "3"},
  }
  # Passthrough replaces the whole key, so a bundle can opt out entirely.
  assert services["side"]["logging"] == {"driver": "journald"}


def test_compose_passthrough_may_not_shadow_kelso_managed_keys():
  manifest = b"""
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
compose = { image = "other", healthcheck = { disable = true } }
"""

  with pytest.raises(ConfigError, match="kelso manages these service keys"):
    parse_manifest(manifest, AppID("demo"), Path("manifest.toml"))


def test_the_app_domain_reaches_labels_not_env(tmp_path):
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
""",
  )

  data = run_data(spec, app_domain="photos.kelso.localhost")
  service = make_compose_dict(spec, data)["services"]["main"]

  assert "KLSO_DOMAIN" not in service["environment"]
  assert service["labels"][KELSO_SUBDOMAIN_LABEL] == "photos.kelso.localhost"


def test_a_route_reference_in_env_becomes_the_published_url(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[adv_config]
subdomain = { default = "mealie" }

[run.main]
image = "alpine"
env = { BASE_URL = "${routes.main}", API = "${routes.api}/v1" }

[run.main.routes]
main = { port = "9000" }
api  = { port = "9001" }
""",
  )

  env = make_compose_dict(spec, run_data(spec))["services"]["main"]["environment"]

  # Assigned non-admin routes use the provider domain. Public URLs are
  # https (TLS terminates at the reverse proxy); `scheme` on a route is only
  # how the proxy dials the backend.
  # "main" is the one route that gets the bare app subdomain.
  assert env["BASE_URL"] == "https://mealie.home.example"
  assert env["API"] == "https://api-mealie.home.example/v1"


def test_a_route_reference_survives_alongside_a_config_reference(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[adv_config]
subdomain = { default = "mealie" }

[config]
timezone = { default = "UTC" }

[run.main]
image = "alpine"
env = { GREETING = "${timezone} at ${routes.main}" }

[run.main.routes]
main = { port = "9000" }
""",
  )

  assert spec.run_units["main"].environment["GREETING"] == (
    "${timezone} at ${routes.main}"
  )

  env = make_compose_dict(spec, run_data(spec))["services"]["main"]["environment"]

  assert env["GREETING"] == (
    "${__KELSO_CONFIG__timezone} at https://mealie.home.example"
  )


def test_klso_references_in_env_become_runtime_context(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[adv_config]
subdomain = { default = "jrnl" }

[volumes]
data = { kind = "data" }

[run.main]
image = "alpine"
cmd = ["/bin/sh", "-c", "exec sleep 1"]
volumes = { data = "/data" }

[run.main.env]
DOMAIN = "${klso.domain}"
VOLS = "${klso.volumes}"
CMD = "${klso.cmd}"
ROUTES = "${klso.routes}"

[run.main.routes]
main = { port = "8080" }
""",
  )

  data = run_data(spec, app_domain="jrnl.home.example", host_ports={"main": 41000})
  env = make_compose_dict(spec, data)["services"]["main"]["environment"]

  assert env["DOMAIN"] == "jrnl.home.example"
  assert env["VOLS"] == "data:/data"
  assert env["CMD"] == "/bin/sh -c exec sleep 1"
  assert env["ROUTES"] == "main:8080"
  assert "KLSO_DOMAIN" not in env
  assert "KLSO_VOLUMES" not in env
  assert "KLSO_CMD" not in env
  assert "KLSO_ROUTES" not in env


def test_host_network_mode_is_set_per_service(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "host"

[run.main]
image = "alpine"
""",
  )

  service = make_compose_dict(spec, run_data(spec))["services"]["main"]

  assert service["network_mode"] == "host"


def test_every_run_unit_gets_its_own_service(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "2"
main = "web"
network_mode = "open"

[run.web]
image = "nginx:1.27"

[run.db]
image = "postgres:16"
restart = "no"
""",
  )

  services = make_compose_dict(spec, run_data(spec))["services"]

  assert set(services) == {"web", "db"}
  assert services["db"]["restart"] == "no"
  assert services["web"]["restart"] == "on-failure"
  assert services["db"]["hostname"] == "db"


def test_run_group_always_is_brought_back_by_docker(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "2"
main = "web"
network_mode = "open"

[run.web]
image = "nginx:1.27"

[run.once]
image = "alpine"
restart = "no"
""",
  )

  data = replace(run_data(spec), run_group="always")
  services = make_compose_dict(spec, data)["services"]

  assert services["web"]["restart"] == "unless-stopped"
  assert services["once"]["restart"] == "no"


# --- readiness -------------------------------------------------------------


def test_start_blockers_leave_out_what_loading_repairs_itself():
  operator = ConfigIssue("config api_key is unset", "Set with `kelso config`")
  allocation = ConfigIssue("route web: not allocated", "…", self_healing=True)
  fatal = ConfigIssue("volume data: unreadable", "…", load_blocking=True)

  data = AppRunData(
    app="demo",
    run_path=Path("/kelso/run/demo"),
    app_domain=None,
    volume_links={},
    config_values={},
    routes={},
    route_urls={},
    host_mounts=(),
    issues=(operator, allocation, fatal),
    network_mode="open",
  )

  assert data.start_blockers == (operator, fatal)
  assert data.load_blockers == (fatal,)


def test_config_env_names_every_value_including_the_unset_ones():
  data = AppRunData(
    app="demo",
    run_path=Path("/kelso/run/demo"),
    app_domain=None,
    volume_links={},
    config_values={
      "admin_user": ConfigValue(AppConfig("admin_user", False, None, None), "alice"),
      "api_key": ConfigValue(AppConfig("api_key", True, None, None), None),
    },
    routes={},
    route_urls={},
    host_mounts=(),
    issues=(),
    network_mode="open",
  )

  assert data.config_env() == {
    "__KELSO_CONFIG__admin_user": "alice",
    "__KELSO_CONFIG__api_key": "",
  }


# --- unmodelled compose keys ------------------------------------------------
#
# The allowlist exists so that `[run.<unit>.compose]` cannot ask for host root
# without saying so. Nothing here refuses a manifest: the box is the operator's,
# and kelso cannot say what an arbitrary compose key does -- only that it does
# not know, and what was asked for.


def test_allowed_compose_keys_warn_about_nothing(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
compose = { pids_limit = 256, user = "1000:1000", depends_on = ["db"] }

[run.db]
image = "postgres:16"

[run.db.compose]
shm_size = "128mb"
stop_grace_period = "30s"
""",
  )

  assert spec.compose_warnings == ()


def test_unmodelled_compose_keys_warn_once_per_run_unit(tmp_path):
  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
compose = { privileged = true, devcies = ["/dev/sda"], pids_limit = 256 }

[run.side]
image = "alpine"
compose = { pid = "host" }
""",
  )

  main, side = spec.compose_warnings

  assert main.run_unit == "main"
  # pids_limit is allowed, so it is not part of what the operator is shown.
  assert main.options == {"devcies": ["/dev/sda"], "privileged": True}
  assert side.options == {"pid": "host"}

  # Still copied through verbatim -- warning is not refusing.
  services = make_compose_dict(spec, run_data(spec))["services"]
  assert services["main"]["privileged"] is True
  assert services["side"]["pid"] == "host"


def test_compose_warnings_reach_the_access_card(tmp_path):
  from kelso.lib.access import access_card

  spec = spec_of(
    tmp_path,
    """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
compose = { privileged = true }
""",
  )

  first = access_card(spec)[0]
  assert (first.level, first.category, first.summary) == (
    "danger",
    "Host access",
    "main: privileged = true (docker option kelso doesn't check)",
  )


def test_a_managed_key_is_still_refused_outright(tmp_path):
  with pytest.raises(ConfigError, match="kelso manages these service keys"):
    spec_of(
      tmp_path,
      """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"
compose = { image = "nginx" }
""",
    )


COMMANDS_MANIFEST = """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"

[run.worker]
image = "alpine"
shell = ["/bin/bash", "-c"]

[run.idle]
image = "alpine"

[commands.show]
cmd = "printf '[%s]' \\"it's $0\\""
desc = "A command"

[commands.jobs]
cmd = "true"
run_unit = "worker"
"""

TRICKY = ["it's", "a b", "$HOME", ";", "*"]


def test_a_command_runs_in_its_units_shell_with_arguments_as_typed(tmp_path):
  spec = spec_of(tmp_path, COMMANDS_MANIFEST)
  worker = spec.run_units["worker"]
  assert command_argv(worker, spec.commands["jobs"], ["x"]) == [
    "/bin/bash",
    "-c",
    'true "$@"',
    "jobs",
    "x",
  ]
  argv = command_argv(spec.run_units["main"], spec.commands["show"], TRICKY)
  out = subprocess.run(argv, capture_output=True, text=True, timeout=10).stdout
  assert out == "[it's show][it's][a b][$HOME][;][*]"


@pytest.mark.parametrize("target", ["/kelso", "/kelso/conn", "/kelso/../kelso/x"])
def test_nothing_may_be_mounted_under_kelso(tmp_path, target):
  with pytest.raises(ConfigError, match="/kelso is reserved for kelso"):
    spec_of(
      tmp_path,
      f"""\
[app]
version = "1"
network_mode = "open"

[volumes]
data = {{ kind = "data" }}

[run.main]
image = "alpine"
volumes = {{ data = "{target}" }}
""",
    )


@pytest.mark.parametrize("mode", ["open", "watch"])
def test_a_prometheus_port_is_published_on_loopback_alone(tmp_path, mode):
  spec = spec_of(
    tmp_path,
    f"""\
[app]
version = "1"
network_mode = "{mode}"

[run.main]
image = "alpine"

[run.main.ports]
metrics = {{ port = "41001:9090", type = "prometheus" }}
game = {{ port = "41002:7777" }}
""",
  )

  data = run_data(spec)
  if mode == "watch":
    behind = Restricted("10.250.3.0/24", kproxy.source_dir(), "", {})
    data = replace(data, restricted=behind)
  services = make_compose_dict(spec, data)["services"]

  published = [p for service in services.values() for p in service.get("ports", [])]
  assert sorted(p.rsplit(":", 1)[0] for p in published) == [
    "127.0.0.1:41001",
    "41002",
  ]
