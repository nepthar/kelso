import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from kelso.lib.config import GATEWAY_APP, load_config_file
from kelso.lib.gateways import get_gateway_provider
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import load_run_data
from kelso.lib.views import published_routes_view

APP = "routes-demo"
RECIPES = "net.test.recipes"

GATEWAY = """\
[app]
version = "0.1"
network_mode = "open"

[adv_config]
api_token = { secret = true, default = "auto" }

[run.main]
image = "alpine:latest"
routes = { main = { port = "8443", scheme = "https", admin = true } }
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

[sign_in.main]
level = "header"
user_header = "X-Forwarded-User"
headers = { X-Proxy-Secret = "${proxy_secret}" }
entry_path = "/login?redirect=${return_path}"
open_paths = ["/api/", "/.well-known"]
login_paths = ["/login"]

[sign_in.main.check]
path = "/api/me"
headers = ["Authorization"]
query = ["key"]
"""


def _bundle(kelso_env, app: str, manifest: str) -> None:
  bundle = kelso_env.local_repo / f"{app}.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(manifest)


def _ok(kelso_env, *args: str) -> str:
  result = kelso_env.run(*args)
  assert result.returncode == 0, result.stderr
  return result.stdout


def _ctx(kelso_env) -> KelsoCtx:
  return KelsoCtx(load_config_file(kelso_env.config))


class _FakeKelsoGw:
  def __init__(self, domain: str = "home.example", auth_subdomain: str = "auth"):
    self.domain = domain
    self.auth_subdomain = auth_subdomain
    self.routes: dict[str, dict] = {}
    self.calls: list[tuple[str, str, dict | None, str]] = []

  def request(self, method: str, url: str, *, headers=None, json=None, **_kwargs):
    path = urlsplit(url).path
    token = (headers or {}).get("Authorization", "")
    self.calls.append((method, path, json, token))
    if method == "GET" and path == "/api/routes":
      return _resp(
        200,
        {
          "domain": self.domain,
          "auth_subdomain": self.auth_subdomain,
          "routes": list(self.routes.values()),
        },
      )
    if path.startswith("/api/routes/"):
      sub = path.removeprefix("/api/routes/")
      if method == "PUT":
        if sub == self.auth_subdomain:
          return _resp(
            409,
            {
              "error": "reserved",
              "host": f"{sub}.{self.domain}",
              "owner": GATEWAY_APP,
            },
          )
        existing = self.routes.get(sub)
        if existing and existing["app"] != json["app"]:
          return _resp(
            409,
            {
              "error": "owned",
              "host": f"{sub}.{self.domain}",
              "owner": existing["app"],
            },
          )
        self.routes[sub] = {"subdomain": sub, **json}
        return _resp(200, {"ok": True})
      if method == "DELETE":
        self.routes.pop(sub, None)
        return _resp(200, {"ok": True})
    return _resp(404, {"error": "not found"})


def _resp(status: int, body: dict):
  return SimpleNamespace(
    status_code=status,
    json=lambda: body,
    text=json.dumps(body),
  )


def _fake_gw(monkeypatch, domain: str = "home.example") -> _FakeKelsoGw:
  fake = _FakeKelsoGw(domain=domain)
  monkeypatch.setattr(requests, "request", fake.request)
  return fake


@pytest.fixture
def host(kelso_env):
  with kelso_env.config.open("a") as f:
    f.write('\n[gateway_provider.home]\nkind = "kelso_gw"\ndomain = "home.example"\n')
  _bundle(kelso_env, GATEWAY_APP, GATEWAY)
  _bundle(kelso_env, RECIPES, RECIPES_MANIFEST)
  return kelso_env


def test_assigning_a_route_needs_the_gateway_app_loaded(host):
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=home")

  result = host.run("start", RECIPES)

  assert result.returncode != 0
  assert f"kelso load {GATEWAY_APP}" in result.stderr


def test_start_pushes_route_with_sign_in_metadata_and_no_secrets(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)

  ctx = _ctx(host)
  run_data = load_run_data(ctx.require_loaded_spec(RECIPES), ctx)
  token = _ok(host, "secret", "reveal", GATEWAY_APP, "api_token").strip()
  put = next(c for c in fake.calls if c[0] == "PUT")

  assert put[1] == "/api/routes/recipes"
  assert put[3] == f"Bearer {token}"
  assert put[2] == {
    "app": RECIPES,
    "name": "main",
    "domain": "home.example",
    "address": "127.0.0.1",
    "port": run_data.routes["main"].host_port,
    "scheme": "http",
    "sign_in": {
      "level": "header",
      "header_names": ["X-Forwarded-User", "X-Proxy-Secret"],
      "accounts": [],
      "open_paths": ["/api/", "/.well-known"],
      "login_paths": ["/login"],
      "check": {"path": "/api/me", "headers": ["Authorization"], "query": ["key"]},
    },
  }
  assert run_data.config_values["proxy_secret"].value not in json.dumps(put[2])
  assert run_data.route_urls["main"] == "https://recipes.home.example"


def test_unloading_the_app_deletes_its_route(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  _ok(host, "stop", RECIPES)
  assert "recipes" in fake.routes

  _ok(host, "rm", "--yes", RECIPES)

  assert "recipes" not in fake.routes


def test_route_listing_reads_one_gateway_response_each_time(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  ctx = _ctx(host)
  fake.routes["recipes"] = {
    "domain": fake.domain,
    "subdomain": "recipes",
    "app": RECIPES,
    "address": "server",
    "port": 41001,
  }
  fake.routes["other"] = {"domain": "other.example"}
  fake.calls.clear()

  assert published_routes_view(ctx, "home") == [
    {
      "subdomain": "recipes",
      "url": "https://recipes.home.example",
      "destination": "server:41001",
      "app": RECIPES,
    }
  ]
  assert len(fake.calls) == 1
  fake.routes.clear()
  assert published_routes_view(ctx, "home") == []
  assert len(fake.calls) == 2


def test_the_sign_in_host_is_reserved(host, monkeypatch):
  _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", APP)
  _ok(host, "config", APP, "subdomain=auth", "route.main=home")

  result = host.run("start", APP)
  assert result.returncode != 0
  assert "auth.home.example" in result.stderr


def test_validate_reports_domain_mismatch(host, monkeypatch):
  _fake_gw(monkeypatch, domain="other.example")
  _ok(host, "load", GATEWAY_APP)

  errors = get_gateway_provider(_ctx(host), "home").validate()

  assert len(errors) == 1
  assert "other.example" in errors[0]
  assert "home.example" in errors[0]


def test_start_publishes_an_assigned_route_whose_record_names_no_provider(
  host, monkeypatch
):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  ctx = _ctx(host)
  record = dict(ctx.kelso_db.list_routes(RECIPES)["main"])
  del record["providers"]
  ctx.kelso_db.set_route(RECIPES, "main", record)
  fake.calls.clear()

  _ok(host, "restart", RECIPES)

  assert [path for method, path, *_ in fake.calls if method == "PUT"] == [
    "/api/routes/recipes"
  ]
