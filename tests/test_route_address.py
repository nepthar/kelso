from dataclasses import replace

import pytest

import kelso.lib.route_address
from kelso.lib.config import load_config_file
from kelso.lib.route_address import (
  RouteAddress,
  RouteAddressError,
  parse_route_address,
)
from kelso.lib.run_layout import make_compose_dict
from tests.conftest import spec_of
from tests.test_compose import run_data

ADAPTERS = {
  "eth0": ["10.0.0.5"],
  "wlan0": ["192.168.1.20", "192.168.1.21"],
  "docker0": ["172.17.0.1"],
  "wg0": [],
}


@pytest.fixture
def adapters(monkeypatch):
  monkeypatch.setattr(kelso.lib.route_address, "adapter_addresses", lambda: ADAPTERS)
  return ADAPTERS


# ── parsing ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
  ("raw", "parsed"),
  [
    ("", RouteAddress()),
    ("10.0.0.5", RouteAddress(ip="10.0.0.5")),
    ("fd7a::2", RouteAddress(ip="fd7a::2")),
    (" 10.0.0.5 ", RouteAddress(ip="10.0.0.5")),
    ("eth0", RouteAddress(adapters=("eth0",))),
    ("eth0,wlan0", RouteAddress(adapters=("eth0", "wlan0"))),
    ("eth0, wlan0", RouteAddress(adapters=("eth0", "wlan0"))),
    ("enp3s0.100", RouteAddress(adapters=("enp3s0.100",))),
  ],
)
def test_parses_one_ip_or_adapter_names(raw, parsed):
  assert parse_route_address(raw) == parsed


@pytest.mark.parametrize(
  ("raw", "complaint"),
  [
    ("10.0.0.5,10.0.0.6", "a single IP address"),
    ("eth0,10.0.0.5", "a single IP address"),
    ("eth0,eth0", "eth0 listed more than once"),
    ("eth0,", "empty adapter name"),
    ("host.docker.internal", "neither an IP address nor an adapter name"),
    ("eth 0", "neither an IP address nor an adapter name"),
    ("a/b", "neither an IP address nor an adapter name"),
    ("..", "neither an IP address nor an adapter name"),
  ],
)
def test_refuses_anything_else(raw, complaint):
  with pytest.raises(RouteAddressError, match=complaint):
    parse_route_address(raw)


@pytest.mark.parametrize("raw", ["", "10.0.0.5", "fd7a::2", "eth0", "eth0,wlan0"])
def test_writes_back_as_it_was_read(raw):
  assert str(parse_route_address(raw)) == raw


# ── resolving ──────────────────────────────────────────────────────────────


def test_an_ip_resolves_to_itself_without_looking_at_adapters(monkeypatch):
  def boom():
    raise AssertionError("looked at adapters")

  monkeypatch.setattr(kelso.lib.route_address, "adapter_addresses", boom)
  assert parse_route_address("10.0.0.5").addresses() == ("10.0.0.5",)


def test_unset_resolves_to_nothing(adapters):
  assert parse_route_address("").addresses() == ()


def test_adapters_resolve_to_their_ipv4_addresses_in_the_order_named(adapters):
  assert parse_route_address("wlan0,eth0").addresses() == (
    "192.168.1.20",
    "192.168.1.21",
    "10.0.0.5",
  )


def test_an_adapter_without_an_address_is_skipped_while_another_has_one(adapters):
  assert parse_route_address("wg0,eth0").addresses() == ("10.0.0.5",)


def test_refuses_when_no_named_adapter_has_an_address(adapters):
  with pytest.raises(RouteAddressError, match="wg0 has no IPv4 address"):
    parse_route_address("wg0").addresses()


def test_a_missing_adapter_is_skipped_while_another_has_an_address(adapters):
  # A WireGuard or USB adapter disappears entirely when it goes down.
  assert parse_route_address("eth9,eth0").addresses() == ("10.0.0.5",)


def test_refuses_when_no_named_adapter_is_on_this_host(adapters):
  with pytest.raises(RouteAddressError) as refused:
    parse_route_address("eth9").addresses()
  assert str(refused.value) == "route_address: no such adapter eth9"


def test_says_what_is_wrong_with_each_adapter_when_none_resolves(adapters):
  with pytest.raises(RouteAddressError) as refused:
    parse_route_address("eth9,wg0").addresses()
  assert str(refused.value) == (
    "route_address: no such adapter eth9, and wg0 has no IPv4 address"
  )


# ── config.toml ────────────────────────────────────────────────────────────


def _config(tmp_path, route_address: str, extra: str = ""):
  path = tmp_path / "config.toml"
  path.write_text(f'route_address = "{route_address}"\n{extra}')
  return path


def test_config_reads_adapter_names(tmp_path):
  config = load_config_file(_config(tmp_path, "eth0,wlan0"))
  assert config.route_address == RouteAddress(adapters=("eth0", "wlan0"))


def test_config_refuses_a_hostname(tmp_path):
  with pytest.raises(ValueError, match="route_address: 'host.docker.internal'"):
    load_config_file(_config(tmp_path, "host.docker.internal"))


def test_config_loads_without_the_adapter_present(tmp_path, adapters):
  # Naming an adapter is checked where it is used, so a missing one cannot
  # take down every kelso command.
  config = load_config_file(_config(tmp_path, "eth9"))
  assert config.route_address == RouteAddress(adapters=("eth9",))


def test_links_use_the_first_resolved_address(tmp_path, adapters):
  assert load_config_file(_config(tmp_path, "wlan0,eth0")).link_address == (
    "192.168.1.20"
  )


def test_links_fall_back_to_localhost_when_adapters_do_not_resolve(tmp_path, adapters):
  assert load_config_file(_config(tmp_path, "eth9")).link_address == "localhost"


def test_an_explicit_link_address_wins(tmp_path, adapters):
  config = load_config_file(_config(tmp_path, "eth0", 'link_address = "kelso.lan"\n'))
  assert config.link_address == "kelso.lan"


# ── where route ports are published ────────────────────────────────────────

MANIFEST = """\
[app]
version = "1"
network_mode = "open"

[run.main]
image = "alpine"

[run.main.routes]
main = { port = "8080" }

[run.main.ports]
dns  = { port = "53/udp" }
"""


def test_route_ports_are_published_on_every_resolved_address(tmp_path):
  spec = spec_of(tmp_path, MANIFEST)
  data = replace(
    run_data(spec, host_ports={"main": 41000, "dns": 41001}),
    route_binds=("10.0.0.5", "192.168.1.20"),
  )
  service = make_compose_dict(spec, data)["services"]["main"]

  assert service["ports"] == [
    "10.0.0.5:41000:8080",
    "192.168.1.20:41000:8080",
    "41001:53/udp",
  ]


def test_route_ports_go_on_every_interface_without_a_route_address(tmp_path):
  spec = spec_of(tmp_path, MANIFEST)
  data = run_data(spec, host_ports={"main": 41000, "dns": 41001})
  service = make_compose_dict(spec, data)["services"]["main"]

  assert service["ports"] == ["41000:8080", "41001:53/udp"]


# ── end to end ─────────────────────────────────────────────────────────────


def test_start_publishes_routes_on_the_adapters_address(kelso_env, adapters):
  kelso_env.set_route_address("eth0")
  started = kelso_env.run("start", "ports-demo")
  assert started.returncode == 0, started.stderr
  assert "http://10.0.0.5:41000" in started.stdout


def test_start_refuses_routes_without_a_route_address(kelso_env):
  kelso_env.set_route_address(None)
  refused = kelso_env.run("start", "ports-demo")
  assert refused.returncode == 1
  assert "route_address is unset, so routes cannot be published" in refused.stderr


def test_an_app_without_routes_needs_no_route_address(kelso_env):
  kelso_env.set_route_address(None)
  bundle = kelso_env.local_repo / "quiet.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(
    '[app]\nversion = "1"\nnetwork_mode = "open"\n\n[run.main]\nimage = "alpine"\n'
  )
  started = kelso_env.run("start", "quiet")
  assert started.returncode == 0, started.stderr


def test_start_refuses_an_adapter_this_host_does_not_have(kelso_env, adapters):
  kelso_env.set_route_address("eth9")
  refused = kelso_env.run("start", "ports-demo")
  assert refused.returncode == 1
  assert "eth9" in refused.stderr
  assert "route_address" in refused.stderr


def test_providers_point_at_the_first_adapters_address(kelso_env, adapters):
  from kelso.lib.gateways import get_gateway_provider
  from kelso.lib.kelso import KelsoCtx

  kelso_env.set_route_address("wlan0,eth0")
  kelso_env.config.write_text(
    kelso_env.config.read_text()
    + """
[gateway_provider.npm]
kind = "nginx_proxy_manager"
domain = "home.example"
[gateway_provider.npm.args]
endpoint = "http://npm:81"
email = "a@b.c"
password_secret = "gateway_provider.npm.password"
"""
  )
  ctx = KelsoCtx(load_config_file(kelso_env.config))
  ctx.kelso_db.set_secret("gateway_provider.npm.password", "pw")

  assert get_gateway_provider(ctx, "npm").route_address == "192.168.1.20"


# ── when an adapter's address moves ────────────────────────────────────────


def _bound(kelso_env, app: str) -> list[str]:
  import yaml

  compose = yaml.safe_load((kelso_env.run_root / app / "compose.yml").read_text())
  return [port for service in compose["services"].values() for port in service["ports"]]


def _move_eth0(monkeypatch, address: str) -> None:
  monkeypatch.setattr(
    kelso.lib.route_address,
    "adapter_addresses",
    lambda: {**ADAPTERS, "eth0": [address]},
  )


def test_a_moved_address_is_reported_with_the_restart_that_fixes_it(
  kelso_env, adapters, monkeypatch
):
  kelso_env.set_route_address("eth0")
  assert kelso_env.run("start", "ports-demo").returncode == 0
  _move_eth0(monkeypatch, "10.0.0.9")

  doctor = kelso_env.run("doctor")
  assert "published on 10.0.0.5" in doctor.stdout
  assert "now resolves to 10.0.0.9" in doctor.stdout
  assert "`kelso restart ports-demo`" in doctor.stdout

  status = kelso_env.run("status", "ports-demo")
  assert "now resolves to 10.0.0.9" in status.stdout


def test_nothing_is_reported_while_the_address_holds(kelso_env, adapters):
  kelso_env.set_route_address("eth0")
  assert kelso_env.run("start", "ports-demo").returncode == 0

  assert "now resolves to" not in kelso_env.run("doctor").stdout
  assert "now resolves to" not in kelso_env.run("status", "ports-demo").stdout


def test_restart_rebinds_to_the_new_address_on_the_same_ports(
  kelso_env, adapters, monkeypatch
):
  kelso_env.set_route_address("eth0")
  assert kelso_env.run("start", "ports-demo").returncode == 0
  before = _bound(kelso_env, "ports-demo")
  _move_eth0(monkeypatch, "10.0.0.9")

  restarted = kelso_env.run("restart", "ports-demo")
  assert restarted.returncode == 0, restarted.stderr

  assert _bound(kelso_env, "ports-demo") == [
    port.replace("10.0.0.5", "10.0.0.9") for port in before
  ]
  assert "now resolves to" not in kelso_env.run("doctor").stdout
