from dataclasses import fields
from pathlib import Path

import pytest

from kelso.lib.apps import AppID
from kelso.lib.spec import AppSpec
from kelso.lib.spec_diff import Change, compare_specs

BASE = """\
[app]
version = "1"
network_mode = "restrict"

[run.main]
image = "alpine"
"""


def _spec(text: str, app: str = "demo") -> AppSpec:
  return AppSpec.from_bytes(text.encode(), AppID(app), Path("manifest.toml"))


def _changed(diff):
  return {f.name for f in fields(diff) if getattr(diff, f.name)}


def test_different_apps_cannot_be_compared():
  with pytest.raises(ValueError, match="demo.*other"):
    compare_specs(_spec(BASE), _spec(BASE, "other"))


def test_a_version_bump_is_one_property_even_with_several_containers():
  text = BASE + '[run.worker]\nimage = "python"\n'
  diff = compare_specs(_spec(text), _spec(text.replace('"1"', '"2"')))
  assert diff
  assert _changed(diff) == {"app"}
  assert diff.app == {"version": Change("1", "2")}


def test_equivalent_declarations_are_empty():
  first = _spec(
    BASE
    + """
healthcheck = "true"
volumes = { files = "/files" }
routes.main = { port = "8080" }
ports.metrics = { port = "9090" }
connections = ["admin", "events"]
[volumes]
files = { kind = "app" }
[connections]
admin = { kind = "kelso.admin" }
events = { kind = "kelso.app" }
web = { kind = "web", hosts = ["example.org", "example.com"] }
[sign_in.main]
kind = "header"
user_header = "Remote-User"
headers = { A = "one", B = "two" }
open_paths = ["/one", "/two"]
"""
  )
  second = _spec("""
[connections]
events = { kind = "kelso.app" }
web = { kind = "web", hosts = ["EXAMPLE.COM.", "example.org"] }
admin = { kind = "kelso.admin" }
[app]
app_id = "demo"
main = "main"
version = "1"
run_group = "app"
network_mode = "restrict"
[volumes.files]
kind = "app"
src = "files"
readonly = true
[run.main]
image = "alpine" # same image
connections = ["events", "admin"]
healthcheck = ["/bin/sh", "-c", "true"]
volumes.files = "/files"
ports.metrics.port = "9090/tcp"
routes.main = { port = "8080", scheme = "http", admin = false }
[sign_in.main]
kind = "header"
user_header = "Remote-User"
headers = { B = "two", A = "one" }
open_paths = ["/two", "/one"]
""")
  assert not compare_specs(first, second)
  assert not compare_specs(second, first)


def test_app_properties_and_config_defaults():
  first = _spec(BASE + '[config]\nplace = { default = "here" }')
  second = _spec("""
[app]
version = "1"
main = "worker"
network_mode = "ask"
run_group = "network"
display_name = "Example"
author = "Author"
description = "A demo"
url = "https://example.com"
[run.main]
image = "alpine"
[run.worker]
image = "python"
[adv_config]
place = { desc = "Where?" }
[config]
password = { secret = true }
""")
  diff = compare_specs(first, second)
  assert set(diff.app) == {
    "main",
    "network_mode",
    "display_name",
    "author",
    "description",
    "url",
  }
  assert diff.app["main"] == Change("main", "worker")
  assert diff.config.added["password"].secret
  assert diff.config.changed["run_group"].after.default == "network"
  place = diff.config.changed["place"]
  assert place.before.has_default() and not place.after.has_default()
  assert place.after.section == "advanced"


def test_a_volume_definition_is_separate_from_its_mounts():
  text = (
    BASE
    + """
volumes = { data = "/data" }
[run.worker]
image = "python"
volumes = { data = "/db" }
[volumes]
data = { kind = "data", readonly = true }
"""
  )
  first = _spec(text)
  second = _spec(text.replace("true", "false"))
  diff = compare_specs(first, second)
  assert _changed(diff) == {"volumes"}
  assert diff.volumes.changed["data"] == Change(
    first.volumes["data"], second.volumes["data"]
  )

  renamed = _spec(text.replace("data =", "books ="))
  diff = compare_specs(first, renamed)
  assert diff.volumes.removed == first.volumes
  assert diff.volumes.added == renamed.volumes
  assert not diff.volumes.changed
  assert diff.run_units.changed["main"].mounts.added == {"books": "/data"}
  assert diff.run_units.changed["worker"].mounts.removed == {"data": "/db"}


def test_run_unit_changes_keep_command_order_and_compare_maps_by_key():
  first = _spec(
    BASE
    + """
cmd = ["one", "two"]
env = { OLD = "old", SAME = "x", EDIT = "one" }
volumes.data = "/old"
compose.init = true
compose.extra = { flags = [true] }
[volumes]
data = { kind = "data" }
[connections]
api = { kind = "kelso.app" }
[run.old]
image = "busybox"
"""
  )
  second = _spec(
    BASE.replace("alpine", "python")
    + """
cmd = ["two", "one"]
env = { EDIT = "two", NEW = "new", SAME = "x" }
volumes.data = "/new"
compose.init = false
compose.extra = { flags = [1] }
compose.deploy = { replicas = 2 }
connections = ["api"]
mem_limit = "64m"
cpus = 0.5
restart = "no"
shell = ["bash", "-c"]
healthcheck = ["true"]
[volumes]
data = { kind = "data" }
[connections]
api = { kind = "kelso.app" }
[run.new]
image = "busybox"
"""
  )
  diff = compare_specs(first, second)
  assert _changed(diff) == {"run_units"}
  assert diff.run_units.removed == {"old": first.run_units["old"]}
  assert diff.run_units.added == {"new": second.run_units["new"]}
  unit = diff.run_units.changed["main"]
  assert unit.image == Change("alpine", "python")
  assert unit.command == Change(("one", "two"), ("two", "one"))
  assert unit.environment.added == {"NEW": "new"}
  assert unit.environment.removed == {"OLD": "old"}
  assert unit.environment.changed == {"EDIT": Change("one", "two")}
  assert unit.mounts.changed == {"data": Change("/old", "/new")}
  assert unit.compose_extra.changed == {
    "init": Change(True, False),
    "extra": Change({"flags": [True]}, {"flags": [1]}),
  }
  assert unit.compose_extra.added == {"deploy": {"replicas": 2}}
  assert unit.connections == Change(frozenset(), frozenset({"api"}))
  assert unit.mem_limit == Change(None, "64m")
  assert unit.cpus == Change(None, 0.5)
  assert unit.restart == Change("yes", "no")
  assert unit.shell == Change(("/bin/sh", "-c"), ("bash", "-c"))
  assert unit.healthcheck == Change(None, ("true",))


def test_awaiting_an_existing_one_shot_changes_only_startup():
  text = BASE + '[run.build]\nimage = "alpine"\nrestart = "no"\n'
  diff = compare_specs(_spec(text), _spec(text + "startup_await = true"))
  unit = diff.run_units.changed["build"]
  assert _changed(unit) == {"startup_await"}
  assert unit.startup_await == Change(False, True)


def test_routes_ports_and_sign_in_are_reported_once():
  text = (
    BASE
    + """
routes.main = { port = "8080", admin = true }
ports.metrics = { port = "9090" }
[sign_in.main]
open_paths = ["/public"]
"""
  )
  first = _spec(text)
  second = _spec(
    text.replace("true", "false")
    .replace("9090", "9000:9090")
    .replace("/public", "/health")
  )
  diff = compare_specs(first, second)
  assert _changed(diff) == {"routes", "ports"}
  assert diff.routes.changed["main"].before.admin
  assert not diff.routes.changed["main"].after.admin
  assert diff.routes.changed["main"].after.sign_in.client.open_paths == ("/health",)
  assert diff.ports.changed["metrics"].after.host_port == 9000


@pytest.mark.parametrize(
  ("old", "new"), [('desc = "web"', 'desc = "new"'), ("example.com", "example.org")]
)
def test_named_changes_are_sorted_and_keep_connection_details(old, new):
  text = (
    BASE
    + """
[connections]
web = { kind = "web", hosts = ["example.com"], desc = "web" }
api = { kind = "http", address = "nas:80" }
[commands.refresh]
cmd = "fetch"
[cron.daily]
schedule = "0 2 * * *"
command = "refresh"
"""
  )
  first = _spec(text)
  second = _spec(
    text.replace(old, new)
    .replace("nas:80", "nas:81")
    .replace('"fetch"', '"sync"')
    .replace("0 2", "0 3")
  )
  diff = compare_specs(first, second)
  assert list(diff.connections.changed) == ["api", "web"]
  assert diff.connections.changed["web"] == Change(
    first.manifest.connections["web"], second.manifest.connections["web"]
  )
  assert diff.commands.changed["refresh"].after.cmd == "sync"
  assert diff.cron.changed["daily"].after.schedule == "0 3 * * *"
