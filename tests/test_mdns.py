import pytest

import kelso.lib.route_address
from kelso.daemon.mdns import Announcer
from kelso.lib.config import load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.lib.mdns import wanted
from kelso.lib.run_layout import loaded_routes
from tests.fakezeroconf import FakeZeroconfs

APP = "routes-demo"


@pytest.fixture
def adapters(monkeypatch):
  found = {"eth0": ["10.0.0.5"]}
  monkeypatch.setattr(kelso.lib.route_address, "adapter_addresses", lambda: found)
  return found


@pytest.fixture
def host(kelso_env, adapters):
  kelso_env.set_route_address("eth0")
  started = kelso_env.run("start", APP)
  assert started.returncode == 0, started.stderr
  return kelso_env


def ctx_of(kelso_env) -> KelsoCtx:
  return KelsoCtx(load_config_file(kelso_env.config))


def ports(kelso_env) -> dict[str, int]:
  routes = loaded_routes(APP, ctx_of(kelso_env))
  return {name: route.host_port for name, route in routes.items()}


# ── which names ────────────────────────────────────────────────────────────


def test_a_running_app_wants_a_name_for_each_non_admin_route(host):
  names = {(a.route, a.name, a.port) for a in wanted(ctx_of(host), {APP})}
  port = ports(host)
  assert names == {
    ("main", "photos.local", port["main"]),
    ("api", "api-photos.local", port["api"]),
  }


def test_an_app_that_is_not_running_wants_none(host):
  assert wanted(ctx_of(host), set()) == []


def test_an_app_with_broken_route_records_does_not_stop_the_others(host):
  assert host.run("start", "ports-demo").returncode == 0
  ctx = ctx_of(host)
  ctx.kelso_db.set_route("ports-demo", "web", {"providers": "not-a-list"})

  apps = {a.app for a in wanted(ctx_of(host), {APP, "ports-demo"})}
  assert apps == {APP}


# ── announcing ─────────────────────────────────────────────────────────────


def test_announces_each_name_on_the_route_address(host):
  zeroconfs = FakeZeroconfs()
  Announcer(zeroconfs).sync(ctx_of(host), {APP})

  port = ports(host)
  assert zeroconfs.current.interfaces == ["10.0.0.5"]
  assert zeroconfs.servers() == {
    "photos.local.": (port["main"], ["10.0.0.5"]),
    "api-photos.local.": (port["api"], ["10.0.0.5"]),
  }
  assert set(zeroconfs.current.services) == {
    "photos._http._tcp.local.",
    "api-photos._http._tcp.local.",
  }


def test_status_shows_the_announced_names(host):
  Announcer(FakeZeroconfs()).sync(ctx_of(host), {APP})

  status = host.run("status", APP).stdout
  port = ports(host)
  assert f"http://photos.local:{port['main']} (mDNS)" in status
  assert f"http://api-photos.local:{port['api']} (mDNS)" in status
  assert "admin.local" not in status


def test_a_stopped_app_is_withdrawn(host):
  zeroconfs = FakeZeroconfs()
  announcer = Announcer(zeroconfs)
  announcer.sync(ctx_of(host), {APP})
  announcer.sync(ctx_of(host), set())

  assert zeroconfs.current.services == {}
  assert "(mDNS)" not in host.run("status", APP).stdout


def test_syncing_again_changes_nothing(host):
  zeroconfs = FakeZeroconfs()
  announcer = Announcer(zeroconfs)
  announcer.sync(ctx_of(host), {APP})
  before = dict(zeroconfs.current.services)
  announcer.sync(ctx_of(host), {APP})

  assert len(zeroconfs.made) == 1
  assert zeroconfs.current.services == before


def test_a_name_already_on_the_network_is_reported_not_renamed(host):
  zeroconfs = FakeZeroconfs(taken={"photos._http._tcp.local."})
  Announcer(zeroconfs).sync(ctx_of(host), {APP})

  assert set(zeroconfs.servers()) == {"api-photos.local."}
  doctor = host.run("doctor").stdout
  assert "photos.local is already in use on the local network" in doctor
  assert f"`kelso config {APP} subdomain=<label>`" in doctor
  assert "http://photos.local" not in host.run("status", APP).stdout


def test_a_moved_address_is_announced_afresh(host, adapters):
  zeroconfs = FakeZeroconfs()
  announcer = Announcer(zeroconfs)
  announcer.sync(ctx_of(host), {APP})
  adapters["eth0"] = ["10.0.0.9"]
  announcer.sync(ctx_of(host), {APP})

  assert zeroconfs.made[0].closed
  assert zeroconfs.current.interfaces == ["10.0.0.9"]
  assert {addrs[0] for _, addrs in zeroconfs.servers().values()} == {"10.0.0.9"}


def test_nothing_is_announced_once_route_address_is_unset(host):
  host.set_route_address(None)
  zeroconfs = FakeZeroconfs()
  Announcer(zeroconfs).sync(ctx_of(host), {APP})

  assert zeroconfs.made == []


def test_closing_withdraws_everything(host):
  zeroconfs = FakeZeroconfs()
  announcer = Announcer(zeroconfs)
  announcer.sync(ctx_of(host), {APP})
  announcer.close(ctx_of(host))

  assert zeroconfs.current.services == {}
  assert zeroconfs.current.closed
  assert "(mDNS)" not in host.run("status", APP).stdout


def test_tries_again_when_the_responder_could_not_start(host):
  zeroconfs = FakeZeroconfs()

  def flaky(interfaces):
    if not zeroconfs.made:
      zeroconfs.made.append(None)
      raise OSError("[Errno 98] Address already in use")
    return zeroconfs(interfaces)

  announcer = Announcer(flaky)
  with pytest.raises(OSError):
    announcer.sync(ctx_of(host), {APP})
  announcer.sync(ctx_of(host), {APP})

  assert set(zeroconfs.servers()) == {"photos.local.", "api-photos.local."}
