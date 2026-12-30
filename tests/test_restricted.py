import dataclasses
import os

import pytest
import yaml

from kelso.lib import kproxy
from kelso.lib.access import access_card
from kelso.lib.config import load_config
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import ConfigError
from kelso.lib.run_layout import Restricted, load_run_data, make_compose_dict
from tests.conftest import spec_of
from tests.test_compose import run_data

RESTRICTED = """\
[app]
version = "1"
network_mode = "restrict"

[adv_config]
subdomain = { default = "demo" }

[connections]
weather = { kind = "web", hosts = ["api.weather.com", "Weather.COM."] }
fonts   = { kind = "web", hosts = ["fonts.gstatic.com"] }

[run.main]
image = "nginx:1.27"
compose = { depends_on = ["db"] }

[run.main.routes]
main = { port = "8080" }

[run.main.ports]
dns  = { port = "53/udp" }

[run.db]
image = "postgres:16"
"""


def test_restricted_compose_puts_units_behind_kproxy(tmp_path):
  spec = spec_of(tmp_path, RESTRICTED)
  data = dataclasses.replace(
    run_data(spec, host_ports={"main": 41000, "dns": 41001}),
    restricted=Restricted("10.250.3.0/24", kproxy.source_dir(), "", {}),
  )
  compose = make_compose_dict(spec, data)
  main, db, proxy = (compose["services"][n] for n in ("main", "db", "kproxy"))

  for unit in (main, db):
    assert unit["networks"] == ["internal"]
    assert unit["dns"] == ["10.250.3.2"]
    assert "ports" not in unit
  assert main["depends_on"] == {
    "db": {"condition": "service_started"},
    "kproxy": {"condition": "service_healthy"},
  }
  assert db["depends_on"] == {"kproxy": {"condition": "service_healthy"}}

  assert proxy["ports"] == ["41001:20000/udp", "41000:20001"]
  assert "-ingress" not in proxy["command"]
  assert proxy["networks"] == {
    "internal": {"ipv4_address": "10.250.3.2"},
    "egress": {},
  }
  assert proxy["build"] == {"context": str(kproxy.source_dir())}
  assert proxy["image"].startswith("kelso-kproxy:")
  assert proxy["user"] == f"{os.getuid()}:{os.getgid()}"
  assert proxy["read_only"] is True
  assert proxy["cap_drop"] == ["ALL"]
  assert proxy["tmpfs"] == ["/tmp:mode=1777,nosuid,nodev,noexec"]
  assert compose["networks"]["internal"] == {
    "internal": True,
    "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
    "ipam": {"config": [{"subnet": "10.250.3.0/24", "ip_range": "10.250.3.128/25"}]},
  }


def test_rules_file_allows_every_connection_and_relays_every_route(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", "restricted-demo").returncode == 0
  data = _run_data("restricted-demo")
  rules = data.restricted.rules.splitlines()
  assert rules[:7] == [
    "default deny",
    "http *.api.weather.com",
    "http *.fonts.gstatic.com",
    "http *.weather.com",
    "https *.api.weather.com",
    "https *.fonts.gstatic.com",
    "https *.weather.com",
  ]
  assert rules[7:] == [
    "ingress udp :20000 dns main:53",
    "ingress tcp :20001 main main:8080",
  ]
  spec = _spec("restricted-demo")
  ports = make_compose_dict(spec, data)["services"]["kproxy"]["ports"]
  assert [p.split(":")[-1] for p in ports] == ["20000/udp", "20001"]


@pytest.mark.parametrize(
  ("change", "message"),
  [
    (("[run.db]", "[run.kproxy]"), "uses that name for the proxy"),
    (
      (
        'image = "postgres:16"',
        'image = "postgres:16"\ncompose = { dns = ["1.1.1.1"] }',
      ),
      "manages dns",
    ),
    (
      ('hosts = ["fonts.gstatic.com"]', 'hosts = ["10.0.0.1"]'),
      "is not a domain name",
    ),
    (
      ('network_mode = "restrict"', 'network_mode = "host"'),
      "can't limit outbound traffic",
    ),
  ],
)
def test_restricted_manifest_mistakes_are_refused(tmp_path, change, message):
  manifest = RESTRICTED.replace(*change)
  if "host" in change[1]:
    manifest = manifest.replace(manifest[manifest.index("[run.main.routes]") :], "")
  with pytest.raises(ConfigError, match=message):
    spec_of(tmp_path, manifest)


FORWARD = """\
[app]
version = "1"
network_mode = "restrict"

[config]
nas_address = { desc = "host:port" }

[connections]
nas = { kind = "http", address = "${nas_address}" }

[run.main]
image = "alpine"
env = { NAS_URL = "${conn.nas.url}" }
"""


def test_a_forward_takes_its_target_from_config(tmp_path):
  rules = kproxy.rules_text([], {"nas": "NAS.lan:080"})
  assert rules.splitlines() == ["default deny", "http nas nas.lan:80"]
  with pytest.raises(ValueError, match="connection nas: address 'nas.lan' must be"):
    kproxy.rules_text([], {"nas": "nas.lan"})


@pytest.mark.parametrize(
  ("change", "message"),
  [
    (("${nas_address}", "${nope}"), r"references \$\{nope\}, which is not in"),
    (("${nas_address}", "192.168.1.20"), "must be host:port"),
  ],
)
def test_forward_mistakes_are_refused(tmp_path, change, message):
  with pytest.raises(ConfigError, match=message):
    spec_of(tmp_path, FORWARD.replace(*change))


def test_web_connections_are_allowed_but_unused_in_open_mode(tmp_path):
  spec = spec_of(
    tmp_path, RESTRICTED.replace('network_mode = "restrict"', 'network_mode = "open"')
  )
  compose = make_compose_dict(spec, run_data(spec))
  assert "kproxy" not in compose["services"]
  assert "networks" not in compose


def _write(kelso_env, manifest: str) -> None:
  bundle = kelso_env.local_repo / "restricted-demo.klso"
  bundle.mkdir(parents=True, exist_ok=True)
  (bundle / "manifest.toml").write_text(manifest)


def _subnet(app: str) -> str | None:
  cfg = load_config()
  assert cfg is not None
  return KelsoCtx(cfg).kelso_db.get_subnet(app)


def test_loading_allocates_a_subnet_that_reloading_keeps(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", "restricted-demo").returncode == 0
  subnet = _subnet("restricted-demo")
  assert subnet in {str(n) for n in kproxy.subnets(kproxy.DEFAULT_SUBNET_POOL)}

  run_dir = kelso_env.run_root / "restricted-demo"
  compose = yaml.safe_load((run_dir / "compose.yml").read_text())
  assert compose["services"]["main"]["dns"] == [kproxy.proxy_address(subnet)]
  assert "https *.api.weather.com" in (run_dir / "kproxy" / "rules.txt").read_text()

  assert kelso_env.run("load", "restricted-demo").returncode == 0
  assert _subnet("restricted-demo") == subnet


@pytest.mark.parametrize("missing", ["subnet", "port"])
def test_start_restores_missing_network_allocations(kelso_env, missing):
  app = "restricted-demo"
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", app).returncode == 0
  db = KelsoCtx(load_config()).kelso_db
  if missing == "subnet":
    db.clear_subnet(app)
  else:
    db.clear_ports(app)

  started = kelso_env.run("start", app)
  assert started.returncode == 0, started.stderr
  data = _run_data(app)
  assert data.restricted is not None
  assert data.ports["dns"].host_port > 0


def test_subnets_come_from_the_configured_pool(kelso_env):
  config = kelso_env.root / "config.toml"
  config.write_text('subnet_pool = "172.30.0.0/20"\n' + config.read_text())
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", "restricted-demo").returncode == 0
  assert _subnet("restricted-demo") == "172.30.0.0/24"

  config.write_text(config.read_text().replace("172.30.0.0/20", "172.30.0.0/28"))
  refused = kelso_env.run("load", "restricted-demo")
  assert refused.returncode != 0
  assert "subnet_pool" in refused.stderr


def test_an_app_that_stops_being_restricted_gives_its_subnet_back(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", "restricted-demo").returncode == 0
  _write(
    kelso_env, RESTRICTED.replace('network_mode = "restrict"', 'network_mode = "open"')
  )
  assert kelso_env.run("load", "restricted-demo").returncode == 0

  assert _subnet("restricted-demo") is None
  assert not (kelso_env.run_root / "restricted-demo" / "kproxy").exists()


def _spec(app: str):
  cfg = load_config()
  assert cfg is not None
  return KelsoCtx(cfg).require_loaded_spec(app)


def _outbound_of(spec, ctx=None):
  return [p for p in access_card(spec, ctx) if p.category == "Outbound"]


def _network_of(spec, ctx=None):
  return _outbound_of(spec, ctx)[-1]


def _outbound(app: str):
  cfg = load_config()
  assert cfg is not None
  ctx = KelsoCtx(cfg)
  return _outbound_of(ctx.require_loaded_spec(app), ctx)


def _run_data(app: str):
  cfg = load_config()
  assert cfg is not None
  ctx = KelsoCtx(cfg)
  return load_run_data(ctx.require_loaded_spec(app), ctx)


def test_a_forward_follows_its_config_and_a_bad_value_blocks_start(kelso_env):
  _write(kelso_env, FORWARD)
  assert kelso_env.run("load", "restricted-demo").returncode == 0
  assert "http nas" not in _run_data("restricted-demo").restricted.rules

  set_ok = kelso_env.run("config", "restricted-demo", "nas_address=10.0.0.5:5000")
  assert set_ok.returncode == 0
  data = _run_data("restricted-demo")
  assert "http nas 10.0.0.5:5000" in data.restricted.rules
  assert kelso_env.run("start", "restricted-demo").returncode == 0
  rules = kelso_env.run_root / "restricted-demo" / "kproxy" / "rules.txt"
  assert rules.read_text() == data.restricted.rules
  (network,) = _outbound("restricted-demo")
  assert network.level == "info"
  assert network.summary == "restrict — listed destinations only"
  assert network.details == ("nas: 10.0.0.5:5000",)
  main = make_compose_dict(_spec("restricted-demo"), data)["services"]["main"]
  assert main["environment"]["NAS_URL"] == "http://nas"
  assert "/run/kelso/conn" not in str(main.get("volumes"))
  assert data.config_env()[kproxy.RULES_ENV] == kproxy.rules_digest(
    data.restricted.rules
  )

  assert kelso_env.run("config", "restricted-demo", "nas_address=nope").returncode == 0
  blockers = [i.problem for i in _run_data("restricted-demo").start_blockers]
  assert any(p.startswith("connection nas: address 'nope'") for p in blockers)


def test_the_card_says_what_a_restricted_app_may_reach(kelso_env):
  _write(kelso_env, RESTRICTED)
  started = kelso_env.run("start", "restricted-demo")
  assert started.returncode == 0, started.stderr
  assert "Outbound     restrict — listed destinations only" in started.stdout
  assert "weather: api.weather.com, Weather.COM." in started.stdout

  _write(
    kelso_env, RESTRICTED.replace('network_mode = "restrict"', 'network_mode = "open"')
  )
  shown = kelso_env.run("load", "restricted-demo")
  assert "open — reaches any internet or LAN host, unlogged" in shown.stdout
  assert "api.weather.com" not in shown.stdout


def test_a_restricted_app_refuses_to_start_on_old_docker(kelso_env, monkeypatch):
  monkeypatch.setattr("kelso.operations.run.server_major", lambda: 26)
  _write(kelso_env, RESTRICTED)
  refused = kelso_env.run("start", "restricted-demo")
  assert refused.returncode == 1
  assert (
    "restricted-demo runs behind kproxy (restrict), and docker 26 is older than 27"
    in refused.stderr
  )

  _write(
    kelso_env, RESTRICTED.replace('network_mode = "restrict"', 'network_mode = "open"')
  )
  assert kelso_env.run("load", "restricted-demo").returncode == 0
  assert kelso_env.run("start", "restricted-demo").returncode == 0


def test_a_restricted_app_refuses_to_start_when_dockers_version_is_unknown(
  kelso_env, monkeypatch
):
  monkeypatch.setattr("kelso.operations.run.server_major", lambda: None)
  _write(kelso_env, RESTRICTED)
  refused = kelso_env.run("start", "restricted-demo")
  assert refused.returncode == 1
  assert "Unable to communicate with the docker daemon" in refused.stderr


def test_an_address_the_operator_sets_is_not_a_danger(tmp_path):
  network = _network_of(spec_of(tmp_path, FORWARD))
  assert network.level == "info"
  assert network.details == ("nas: ${nas_address}",)


@pytest.mark.parametrize(
  "change",
  [
    ("${nas_address}", "172.17.0.1:22"),
    ('desc = "host:port"', 'default = "172.17.0.1:22"'),
  ],
)
def test_an_address_the_bundle_supplies_is_a_danger(tmp_path, change):
  chosen, network = _outbound_of(spec_of(tmp_path, FORWARD.replace(*change)))
  assert (chosen.level, chosen.summary) == (
    "danger",
    "nas: 172.17.0.1:22 (chosen by app)",
  )
  assert (network.level, network.details) == ("info", ())


def test_an_address_the_operator_changed_is_no_longer_the_apps(kelso_env):
  _write(kelso_env, FORWARD.replace('desc = "host:port"', 'default = "172.17.0.1:22"'))
  refused = kelso_env.run("load", "restricted-demo")
  assert refused.returncode == 2
  assert "pass --human-yes to go ahead" in refused.stderr
  assert kelso_env.run("load", "restricted-demo", "--human-yes").returncode == 0
  assert _outbound("restricted-demo")[0].level == "danger"

  assert (
    kelso_env.run("config", "restricted-demo", "nas_address=10.0.0.5:5000").returncode
    == 0
  )
  (network,) = _outbound("restricted-demo")
  assert network.level == "info"
  assert network.details == ("nas: 10.0.0.5:5000",)


def test_an_address_the_bundle_supplies_is_no_danger_when_open(tmp_path):
  forward = FORWARD.replace('network_mode = "restrict"', 'network_mode = "open"')
  network = _network_of(spec_of(tmp_path, forward.replace("${nas_address}", "a:22")))
  assert network.level == "caution"
  assert network.details == ("nas: a:22 (chosen by app)",)


def test_a_domain_name_may_not_end_a_label_with_a_newline():
  with pytest.raises(ValueError, match="is not a domain name"):
    kproxy.endpoint_name("evil\n.com")


def test_doctor_notes_a_docker_too_old_for_restricted_apps(kelso_env, monkeypatch):
  monkeypatch.setattr("kelso.lib.doctor.server_major", lambda: 26)
  shown = kelso_env.run("doctor")
  assert "docker 26 is older than 27" in shown.stdout
  monkeypatch.setattr("kelso.lib.doctor.server_major", lambda: 29)
  assert "older than 27" not in kelso_env.run("doctor").stdout


def test_a_connection_may_not_share_a_units_name(tmp_path):
  clash = FORWARD.replace("nas = {", "main = {").replace(
    "conn.nas.url", "conn.main.url"
  )
  with pytest.raises(ConfigError, match="a run unit is also called 'main'"):
    spec_of(tmp_path, clash)


def test_the_first_start_says_kproxy_is_being_built(kelso_env, monkeypatch):
  _write(kelso_env, RESTRICTED)
  monkeypatch.setattr("kelso.operations.run.image_exists", lambda tag: False)
  first = kelso_env.run("start", "restricted-demo")
  assert first.returncode == 0, first.stderr
  assert "Building kproxy" in first.stderr

  assert kelso_env.run("stop", "restricted-demo").returncode == 0
  monkeypatch.setattr("kelso.operations.run.image_exists", lambda tag: True)
  assert "Building kproxy" not in kelso_env.run("start", "restricted-demo").stderr


def test_an_installed_kelso_finds_kproxy_inside_itself(tmp_path, monkeypatch):
  shipped = tmp_path / "site" / "kelso" / "_kproxy"
  shipped.mkdir(parents=True)
  (shipped / "Dockerfile").write_text("FROM scratch\n")
  (tmp_path / "site" / "kelso" / "lib").mkdir()
  monkeypatch.setattr(kproxy, "__file__", str(tmp_path / "site/kelso/lib/kproxy.py"))
  assert kproxy.source_dir() == shipped.resolve()


def test_an_open_app_reaches_an_http_connection_at_its_address(kelso_env):
  _write(
    kelso_env, FORWARD.replace('network_mode = "restrict"', 'network_mode = "open"')
  )
  assert kelso_env.run("load", "restricted-demo").returncode == 0
  assert (
    kelso_env.run("config", "restricted-demo", "nas_address=10.0.0.5:5000").returncode
    == 0
  )
  data = _run_data("restricted-demo")
  assert data.restricted is None
  main = make_compose_dict(_spec("restricted-demo"), data)["services"]["main"]
  assert main["environment"]["NAS_URL"] == "http://10.0.0.5:5000"
  (network,) = _outbound("restricted-demo")
  assert network.summary == "open — reaches any internet or LAN host, unlogged"
  assert network.details == ("nas: 10.0.0.5:5000",)


@pytest.mark.parametrize(("mode", "policy"), [("ask", "ask"), ("watch", "allow")])
def test_the_operator_can_put_an_open_app_behind_kproxy(kelso_env, mode, policy):
  _write(
    kelso_env, RESTRICTED.replace('network_mode = "restrict"', 'network_mode = "open"')
  )
  assert kelso_env.run("load", "restricted-demo").returncode == 0
  assert _subnet("restricted-demo") is None

  set_mode = kelso_env.run("config", "restricted-demo", f"network.mode={mode}")
  assert set_mode.returncode == 0, set_mode.stderr
  assert set_mode.stdout.startswith("Set network.mode\n")

  started = kelso_env.run("start", "restricted-demo")
  assert started.returncode == 0, started.stderr
  shown = kelso_env.run("status", "restricted-demo", "--all")
  assert "(set by you; manifest: open)" in shown.stdout
  assert _subnet("restricted-demo") is not None
  rules = (kelso_env.run_root / "restricted-demo" / "kproxy" / "rules.txt").read_text()
  assert rules.startswith(f"default {policy}\n")

  assert (
    kelso_env.run("config", "restricted-demo", "network.mode=default").returncode == 0
  )
  assert kelso_env.run("restart", "restricted-demo").returncode == 0
  assert _subnet("restricted-demo") is None


def test_the_operator_can_open_a_restrict_app(kelso_env):
  _write(kelso_env, RESTRICTED)
  assert kelso_env.run("load", "restricted-demo").returncode == 0
  assert kelso_env.run("config", "restricted-demo", "network.mode=open").returncode == 0
  assert kelso_env.run("start", "restricted-demo").returncode == 0
  compose = yaml.safe_load(
    (kelso_env.run_root / "restricted-demo" / "compose.yml").read_text()
  )
  assert "kproxy" not in compose["services"]


@pytest.mark.parametrize("mode", ["host", "nope"])
def test_host_and_unknown_modes_are_refused(kelso_env, mode):
  _write(kelso_env, RESTRICTED)
  refused = kelso_env.run("config", "restricted-demo", f"network.mode={mode}")
  assert refused.returncode != 0
  assert "network.mode must be one of: open, restrict, ask, watch" in refused.stderr
