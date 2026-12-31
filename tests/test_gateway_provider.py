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
routes = { main = { port = "9000", desc = "Recipe library" } }

[sign_in.main]
kind = "header"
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
    self.rules: dict[str, dict] = {}
    self.problem = ""
    self.calls: list[tuple[str, str, dict | None, str]] = []

  def request(
    self, method: str, url: str, *, headers=None, json=None, params=None, **_kwargs
  ):
    path = urlsplit(url).path
    token = (headers or {}).get("Authorization", "")
    self.calls.append((method, path, json if params is None else params, token))
    if path.startswith(("/api/requests", "/api/rules")):
      return self._live(method, path, json, params)
    if method == "GET" and path == "/api/routes":
      return _resp(
        200,
        {
          "domains": [self.domain],
          "sign_in_domain": self.domain,
          "auth_subdomain": self.auth_subdomain,
          "routes": list(self.routes.values()),
        },
      )
    if path.startswith("/api/routes/"):
      sub = path.removeprefix("/api/routes/").removesuffix("." + self.domain)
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

  def _live(self, method: str, path: str, body: dict | None, params: dict | None):
    if path == "/api/requests":
      if (params or {}).get("address") == "nope":
        return _resp(400, {"error": "nope is not an address or a range."})
      refused = dict(REQUEST, method="", path="", status=0, refusal="unknown-name")
      return _resp(200, {"requests": [refused, REQUEST]})
    if path == "/api/rules":
      if method == "GET":
        return _resp(200, {"rules": list(self.rules.values())})
      rule = {**RULE, "when": body["when"], "note": body["note"], "preview": PREVIEW}
      self.rules[rule["id"]] = rule
      return _resp(201, rule | ({"problem": self.problem} if self.problem else {}))
    if path == "/api/rules/preview":
      if body["when"].get("path") == "/a//b":
        return _resp(400, {"error": "/a//b can be read as more than one path"})
      return _resp(200, PREVIEW)
    rule = self.rules[path.split("/")[3]]
    if rule["state"] == "ended":
      return _resp(409, {"error": f"{rule['id']} has already ended"})
    rule.update(state="ended", ended_by="kelso")
    return _resp(200, rule)


REQUEST = {
  "time": "2026-12-15T10:00:00.123Z",
  "client": "203.0.113.7",
  "host": "photos.home.example",
  "method": "POST",
  "path": "/wp-login.php\u009b2J\u202e",
  "status": 403,
  "rule": "r-1a2b3c4d",
}
SUMMARY = (
  "Block paths starting /wp- from 203.0.113.0/24, for visitors from the internet"
)
PREVIEW = {
  "examined": 40,
  "oldest": "2026-12-15T09:00:00Z",
  "matched": 3,
  "answered": 1,
  "addresses": 2,
  "hosts": {"photos.home.example": 3},
  "sample": [REQUEST],
  "summary": SUMMARY,
  "hint": "",
}
RULE = {
  "id": "r-1a2b3c4d",
  "summary": SUMMARY,
  "state": "active",
  "expires_at": "2026-12-15T11:00:00Z",
  "ended_at": None,
  "ended_by": None,
  "taken": True,
  "hits": 3,
}
WHEN = {"addresses": ["203.0.113.0/24"], "path": "/wp-", "path_is": "prefix"}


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

  assert put[1] == "/api/routes/recipes.home.example"
  assert put[3] == f"Bearer {token}"
  assert put[2] == {
    "app": RECIPES,
    "name": "main",
    "desc": "Recipe library",
    "admin": False,
    "domain": "home.example",
    "address": "127.0.0.1",
    "port": run_data.routes["main"].host_port,
    "scheme": "http",
    "sign_in": {
      "kind": "header",
      "header_names": ["X-Forwarded-User", "X-Proxy-Secret"],
      "lists_accounts": False,
      "open_paths": ["/api/", "/.well-known"],
      "login_paths": ["/login"],
      "check": {"path": "/api/me", "headers": ["Authorization"], "query": ["key"]},
    },
  }
  assert run_data.config_values["proxy_secret"].value not in json.dumps(put[2])
  assert run_data.route_urls["main"] == "https://recipes.home.example"


def test_registration_preserves_admin_on_explicitly_assigned_routes(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  host.config.write_text(
    host.config.read_text().replace(
      'default_gateway_provider = "web"', 'default_gateway_provider = "home"'
    )
  )
  app = "net.test.library"
  _bundle(
    host,
    app,
    GATEWAY.replace(
      'routes = { main = { port = "8443", scheme = "https", admin = true } }',
      '[run.main.routes]\nmain = { port = "9000" }\nmetrics = { port = "9001", admin = true }',
    ),
  )
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", app)
  _ok(host, "config", app, "route.metrics=home")
  _ok(host, "start", app)
  assert {
    body["name"]: body["admin"] for method, _, body, _ in fake.calls if method == "PUT"
  } == {"main": False, "metrics": True}


def test_stopping_or_unloading_the_app_deletes_its_route(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  assert "recipes" in fake.routes

  _ok(host, "stop", RECIPES)
  assert "recipes" not in fake.routes

  _ok(host, "start", RECIPES)
  assert "recipes" in fake.routes

  # Unload takes a running app's route with it.
  _ok(host, "unload", "--yes", RECIPES)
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

  assert errors == [
    f"{GATEWAY_APP} does not serve 'home.example'; add the domain on its admin "
    "page, under Settings"
  ]


def test_start_publishes_an_assigned_route_whose_record_names_no_provider(
  host, monkeypatch
):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  _ok(host, "load", RECIPES)
  _ok(host, "config", RECIPES, "route.main=home")
  _ok(host, "start", RECIPES)
  ctx = _ctx(host)
  with ctx.kelso_lock("test") as db:
    record = dict(db.list_routes(RECIPES)["main"])
    record["providers"] = []
    db.set_route(RECIPES, "main", record)
  fake.calls.clear()

  _ok(host, "restart", RECIPES)

  assert [path for method, path, *_ in fake.calls if method == "PUT"] == [
    "/api/routes/recipes.home.example"
  ]


@pytest.mark.parametrize(
  ("argv", "call", "shown"),
  [
    (["requests"], ("GET", "/api/requests", {}), "/wp-login.php"),
    (
      ["requests", "--host", "photos.home.example", "--blocked", "--limit", "5"],
      (
        "GET",
        "/api/requests",
        {"host": "photos.home.example", "blocked": 1, "limit": 5},
      ),
      "r-1a2b3c4d",
    ),
    (["rules"], ("GET", "/api/rules", None), "No active rules"),
    (
      ["preview", "--address", "203.0.113.0/24", "--path-prefix", "/wp-"],
      ("POST", "/api/rules/preview", {"when": WHEN}),
      "matches 3 from 2 addresses; 1 of them were answered",
    ),
  ],
)
def test_gateway_reads_change_nothing(host, monkeypatch, argv, call, shown):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  fake.calls.clear()

  out = _ok(host, "gateway", *argv)

  assert [c[:3] for c in fake.calls] == [call]
  assert shown in out


def test_gateway_block_previews_and_asks_before_adding_a_rule(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  block = ["gateway", "block", "--address", "203.0.113.0/24", "--path-prefix", "/wp-"]

  refused = host.run(*block)
  declined = host.run(*block, input="n\n", tty=True)

  assert refused.returncode == 2
  assert "--yes" in refused.stderr
  assert declined.returncode == 0
  assert SUMMARY in declined.stdout
  assert "Nothing blocked." in declined.stdout
  assert not fake.rules

  added = json.loads(
    _ok(host, *block, "--for", "24h", "--note", "scanner", "--yes", "--json")
  )

  assert added["id"] == RULE["id"]
  assert fake.calls[-1][1:3] == (
    "/api/rules",
    {"when": WHEN, "note": "scanner", "lasts": "24h"},
  )
  assert "2026-12-15 11:00:00" in _ok(host, "gateway", "rules")

  fake.problem = "Saved, but the frontend did not answer."
  stored = host.run(*block, "--yes")
  assert stored.returncode == 1
  assert f"Blocked as {RULE['id']}" in stored.stdout
  assert f"stored {RULE['id']}, but it blocks nothing yet" in stored.stderr

  fake.rules[RULE["id"]]["taken"] = False
  assert "not sent" in _ok(host, "gateway", "rules")


@pytest.mark.parametrize(
  "argv, problem",
  [
    (["preview", "--path", "/a//b"], "more than one path"),
    (["block", "--path", "/a//b"], "more than one path"),
    (["requests", "--address", "nope"], "nope is not an address"),
  ],
)
def test_gateway_exits_2_when_the_gateway_refuses_the_input(
  host, monkeypatch, argv, problem
):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)

  refused = host.run("gateway", *argv)

  assert refused.returncode == 2
  assert problem in refused.stderr
  assert not fake.rules


def test_gateway_tables_escape_what_a_visitor_sent(host, monkeypatch):
  _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)

  out = _ok(host, "gateway", "requests")

  assert "unknown-name" in out
  assert "/wp-login.php\\u009b2J\\u202e" in out
  assert "\u009b" not in out and "\u202e" not in out


def test_gateway_unblock_ends_a_rule_once(host, monkeypatch):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  fake.rules[RULE["id"]] = dict(RULE)

  assert f"Ended {RULE['id']}" in _ok(host, "gateway", "unblock", RULE["id"])
  again = host.run("gateway", "unblock", RULE["id"])

  assert again.returncode == 1
  assert "has already ended" in again.stderr
  assert RULE["id"] in _ok(host, "gateway", "rules", "--all")


@pytest.mark.parametrize(
  ("argv", "code", "error"),
  [
    (["gateway", "block", "--yes"], 2, "at least one condition"),
    (["gateway", "requests", "--limit", "0"], 2, "between 1 and 1000"),
    (["gateway", "requests", "--limit", "2000"], 2, "between 1 and 1000"),
    (["gateway", "rules", "--provider", "none"], 1, "not a kelso-gw gateway"),
    (["gateway", "rules"], 1, "found none"),
  ],
)
def test_gateway_refusals(host, monkeypatch, argv, code, error):
  fake = _fake_gw(monkeypatch)
  _ok(host, "load", GATEWAY_APP)
  if argv == ["gateway", "rules"]:
    # A remote provider's token may only add routes.
    text = host.config.read_text().replace(
      'kind = "kelso_gw"', 'kind = "kelso_gw_remote"'
    )
    host.config.write_text(text)
  fake.calls.clear()

  result = host.run(*argv)

  assert (result.returncode, fake.calls) == (code, [])
  assert error in result.stderr
