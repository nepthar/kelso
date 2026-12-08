import tomllib

import pytest

from kelso.lib.config import GATEWAY_APP, load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.lib.mdns import MDNS_NAMES, SIGN_IN_HOST, wanted
from kelso.lib.run_layout import load_run_data

APP = "routes-demo"
RECIPES = "net.test.recipes"

GATEWAY = """\
[app]
version = "0.1"
network_mode = "open"

[volumes]
temp = { kind = "temp" }

[run.main]
image = "alpine:latest"
volumes = { temp = "/gateway" }
"""

RECIPES_MANIFEST = """\
[app]
version = "1.0"
network_mode = "open"

[config]
proxy_secret = { secret = true, default = "auto" }

[run.main]
image = "alpine:latest"
routes = { main = { port = "9000" } }

[sign_in]
level = "header"
user_header = "X-Forwarded-User"
headers = { X-Proxy-Secret = "${proxy_secret}" }
"""


def _bundle(kelso_env, app: str, manifest: str) -> None:
  bundle = kelso_env.local_repo / f"{app}.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(manifest)


def _ok(kelso_env, *args: str) -> str:
  result = kelso_env.run(*args)
  assert result.returncode == 0, result.stderr
  return result.stdout


def _apps_dir(kelso_env):
  return kelso_env.volumes_root / "temp" / GATEWAY_APP / "temp" / "apps"


def _ctx(kelso_env) -> KelsoCtx:
  return KelsoCtx(load_config_file(kelso_env.config))


@pytest.fixture
def host(kelso_env):
  with kelso_env.config.open("a") as f:
    f.write('\n[route_provider.lan]\nkind = "gateway"\ndomain = "local"\n')
  _bundle(kelso_env, GATEWAY_APP, GATEWAY)
  _bundle(kelso_env, RECIPES, RECIPES_MANIFEST)
  return kelso_env


def test_assigning_a_route_needs_the_gateway_app_loaded(host):
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=lan")

  result = host.run("start", RECIPES)

  assert result.returncode != 0
  assert f"kelso load {GATEWAY_APP}" in result.stderr


def test_start_writes_the_apps_file_with_sign_in_refs_not_values(host):
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=lan")
  _ok(host, "start", RECIPES)

  text = (_apps_dir(host) / f"{RECIPES}.toml").read_text()
  doc = tomllib.loads(text)
  ctx = _ctx(host)
  run_data = load_run_data(ctx.require_loaded_spec(RECIPES), ctx)
  [route] = doc["routes"]

  assert doc["app"] == RECIPES
  assert route == {
    "subdomain": "recipes",
    "domain": "local",
    "address": "127.0.0.1",
    "port": run_data.routes["main"].host_port,
    "scheme": "http",
  }
  assert doc["sign_in"] == {
    "level": "header",
    "user_header": "X-Forwarded-User",
    "headers": {"X-Proxy-Secret": "${proxy_secret}"},
  }
  assert run_data.config_values["proxy_secret"].value not in text
  assert run_data.route_urls["main"] == "http://recipes.local"


def test_status_drops_the_mdns_port_line_for_a_name_the_gateway_answers(host):
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=lan")
  _ok(host, "start", RECIPES)
  _ctx(host).app_store(RECIPES).set_meta(MDNS_NAMES, {"main": "recipes.local"})

  status = _ok(host, "status", RECIPES)

  assert "http://recipes.local" in status
  assert "(mDNS)" not in status


def test_unloading_the_app_deletes_its_file(host):
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=lan")
  _ok(host, "start", RECIPES)
  _ok(host, "stop", RECIPES)
  assert (_apps_dir(host) / f"{RECIPES}.toml").is_file()

  _ok(host, "rm", "--yes", RECIPES)

  assert not (_apps_dir(host) / f"{RECIPES}.toml").exists()


def test_the_sign_in_host_is_reserved_and_announced_while_the_gateway_runs(host):
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", APP)
  _ok(host, "config", APP, "subdomain=auth", "route.main=lan")

  result = host.run("start", APP)
  assert result.returncode != 0
  assert "auth.local" in result.stderr

  ctx = _ctx(host)
  assert [a for a in wanted(ctx, set()) if a.route == SIGN_IN_HOST] == []
  [found] = [a for a in wanted(ctx, {GATEWAY_APP}) if a.route == SIGN_IN_HOST]
  assert (found.app, found.name, found.scheme, found.port) == (
    GATEWAY_APP,
    "auth.local",
    "http",
    80,
  )


def test_starting_the_gateway_app_writes_running_apps_files_again(host):
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=lan")
  _ok(host, "start", RECIPES)
  path = _apps_dir(host) / f"{RECIPES}.toml"
  before = path.read_text()
  path.unlink()

  _ok(host, "start", GATEWAY_APP)

  assert path.read_text() == before
