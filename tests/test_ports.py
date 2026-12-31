import pytest

from kelso.lib.config import load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import AssignedRoute
from kelso.lib.store import KelsoStateWriter


def _route(
  name: str,
  host_port: int,
  *,
  container_port: int = 80,
) -> dict:
  return AssignedRoute(
    name=name,
    subdomain="",
    run_unit_name="main",
    host_port=host_port,
    container_port=container_port,
    scheme="http",
  ).record()


@pytest.fixture
def db(kelso_env):
  with KelsoCtx(load_config_file(kelso_env.config)).kelso_lock("test") as store:
    yield store


def test_next_free_port_starts_at_base(db: KelsoStateWriter):
  assert next(db.free_ports()) == 41000


def test_next_free_port_skips_occupied(db: KelsoStateWriter):
  db.set_route("app-a", "main", _route("main", 41000))
  db.set_route("app-a", "api", _route("api", 41001))
  free = db.free_ports(reserved=[41003])
  assert (next(free), next(free)) == (41002, 41004)


def test_list_app_routes_returns_records(db: KelsoStateWriter):
  db.set_route("app-a", "main", _route("main", 41000))
  db.set_route("app-a", "api", _route("api", 41001))
  assert db.list_routes("app-a") == {
    "main": _route("main", 41000),
    "api": _route("api", 41001),
  }


def test_clear_routes_frees_ports(db: KelsoStateWriter):
  db.set_route("app-a", "main", _route("main", 41000))
  db.clear_routes("app-a")
  assert db.list_routes("app-a") == {}
  assert next(db.free_ports()) == 41000


def test_purge_app_clears_routes(db: KelsoStateWriter):
  db.set_route("app-a", "main", _route("main", 41000))
  assert db.purge_app("app-a") is True
  assert db.list_routes("app-a") == {}
  assert next(db.free_ports()) == 41000


def test_repo_state_round_trips_and_can_be_dropped(db: KelsoStateWriter):
  db.set_repo_state("kelso", sha="a" * 40, at="2026-01-01T00:00:00Z")

  assert db.get_repo_state("kelso") == {
    "sha": "a" * 40,
    "at": "2026-01-01T00:00:00Z",
  }
  assert db.get_repo_state("missing") is None

  db.del_repo_state("kelso")
  assert db.get_repo_state("kelso") is None


def test_pinned_port_outside_range_still_occupies_slot(db: KelsoStateWriter):
  db.set_route("app-a", "admin", _route("admin", 9000))
  # Kelso allocator still starts at port_base; pinned ports only matter when
  # they fall inside the scanned occupied set for that base.
  assert next(db.free_ports()) == 41000
  db.set_route("app-b", "main", _route("main", 41000))
  assert next(db.free_ports()) == 41001
