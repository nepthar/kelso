import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import Mock, patch

import pytest

from kelso.lib.apps import AppID
from kelso.lib.config import (
  NONE_ROUTE_PROVIDER_TAG,
  PLACEHOLDER_DOMAIN,
  Config,
  RouteProviderEntry,
  RouteProviderKind,
  format_route_providers,
  load_config_file,
  parse_route_providers,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.loading import assigned_routes, preflight_app_routes
from kelso.lib.manifest import ConfigError, Manifest, _validate_routes
from kelso.lib.recovery import master_key_from
from kelso.lib.routes import (
  PROVIDERS,
  CloudflareTunnelRouteProvider,
  NginxProxyManagerRouteProvider,
  NoopRouteProvider,
  RouteProvider,
  RouteProviderError,
  get_route_provider,
)
from kelso.lib.run_layout import (
  AppRunData,
  AssignedRoute,
  _route_urls,
  provider_route_urls,
)
from kelso.lib.spec import AppSpec
from tests.conftest import TEST_SEED


def _model(body: str) -> Manifest:
  return Manifest.model_validate(tomllib.loads(body))


def _spec(body: str, app_id: str = "io.test.example"):
  return AppSpec.from_bytes(body.encode(), AppID(app_id), Path("manifest.toml"))


ROUTES = """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"

[run.main.routes]
main    = { port = "8080" }
api     = { port = "8081" }
admin   = { port = "8082", admin = true }
default = { port = "8083", admin = true }

[run.main.ports]
metrics = { port = "9090:9091/udp" }
"""


# ── resolution ────────────────────────────────────────────────────────────
def test_admin_defaults_to_false():
  spec = _spec(ROUTES)
  assert spec.routes["main"].admin is False
  assert spec.routes["api"].admin is False


def test_admin_true_resolved():
  spec = _spec(ROUTES)
  assert spec.routes["default"].admin is True
  assert spec.routes["admin"].admin is True


def test_scheme_defaults_to_http():
  spec = _spec(ROUTES)
  assert spec.routes["main"].scheme == "http"
  assert spec.routes["admin"].scheme == "http"


def test_scheme_https_resolved():
  spec = _spec(
    """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"

[run.main.routes]
main  = { port = "8080" }
admin = { port = "8443:8443", scheme = "https" }
"""
  )
  assert spec.routes["main"].scheme == "http"
  assert spec.routes["admin"].scheme == "https"


def test_primary_route_subdomain_is_bare_app_subdomain():
  spec = _spec(ROUTES)
  main = spec.routes["main"]
  assert main.subdomain("photos") == "photos"
  assert main.admin is False


def test_named_route_subdomain_is_prefixed():
  spec = _spec(ROUTES)
  assert spec.routes["api"].subdomain("photos") == "api-photos"
  assert spec.routes["admin"].subdomain("photos") == "admin-photos"


def test_port_spec_parsed_onto_route():
  spec = _spec(ROUTES)
  # bare "8080" -> host auto-assigned, container 8080
  main = spec.routes["main"]
  assert (main.host_port, main.container_port) == (-1, 8080)
  assert main.needs_allocation is True
  # "9090:9091/udp" -> host 9090, container 9091, udp (no allocation)
  metrics = spec.ports["metrics"]
  assert (metrics.host_port, metrics.container_port, metrics.proto) == (
    9090,
    9091,
    "udp",
  )
  assert metrics.needs_allocation is False


def test_routes_report_their_run_unit():
  spec = _spec(ROUTES)
  assert {r.run_unit_name for r in spec.routes.values()} == {"main"}
  # the resolved port also lands on the run unit's port map
  assert set(spec.run_units["main"].routes) == {"main", "api", "admin", "default"}
  assert set(spec.run_units["main"].ports) == {"metrics"}


def test_routes_across_multiple_run_units():
  spec = _spec(
    """
[app]
version = "0.1.0"
main = "web"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.web]
image = "alpine:latest"
[run.web.routes]
main = { port = "8080" }

[run.worker]
image = "alpine:latest"
[run.worker.routes]
metrics = { port = "9090" }
"""
  )
  assert spec.routes["main"].run_unit_name == "web"
  assert spec.routes["metrics"].run_unit_name == "worker"


# ── assigned-route filtering (lifecycle) ───────────────────────────────────
def test_assigned_routes_skips_none_and_unassigned():
  spec = _spec(ROUTES)
  run_data = _run_data(spec, providers={"main": ("web",), "api": ()})
  store = SimpleNamespace(list_route_assignments=lambda: {"api": ["web"]})
  ctx = SimpleNamespace(app_store=lambda _app: store)
  names = {name for name, _, _ in assigned_routes(run_data, ctx)}
  assert names == {"main"}


def test_assigned_routes_yields_each_provider_primary_first():
  spec = _spec(ROUTES)
  run_data = _run_data(spec, providers={"main": ("pangolin", "npm"), "api": ()})
  pairs = [(name, tag) for name, _, tag in assigned_routes(run_data, SimpleNamespace())]
  assert pairs == [("main", "pangolin"), ("main", "npm")]


def test_a_route_published_nowhere_gives_its_address_on_the_host():
  spec = _spec(ROUTES)
  config = SimpleNamespace(link_address="10.0.0.5")
  route = _assigned(spec, "main", providers=())
  on_host = f"{route.scheme}://10.0.0.5:{route.host_port}"
  assert route.host_port > 0
  assert _route_urls({"main": route}, config) == {"main": on_host}
  in_host_mode = f"{route.scheme}://10.0.0.5:{route.container_port}"
  assert _route_urls({"main": route}, config, host_network=True) == {
    "main": in_host_mode
  }


def test_the_first_provider_gives_a_route_its_url():
  spec = _spec(ROUTES)
  domains = {"pangolin": "example.com", "npm": "home.lan"}
  config = SimpleNamespace(
    provider_domain=lambda tag: domains.get(tag, PLACEHOLDER_DOMAIN)
  )
  for order, url in [
    (("pangolin", "npm"), "https://photos.example.com"),
    # Take the primary out and the next one up is the primary.
    (("npm",), "https://photos.home.lan"),
  ]:
    route = _assigned(spec, "main", providers=order)
    assert _route_urls({"main": route}, config) == {"main": url}
    assert route.primary_provider == order[0]
  both = _assigned(spec, "main", providers=("pangolin", "npm"))
  assert provider_route_urls(both, config) == {
    "pangolin": "https://photos.example.com",
    "npm": "https://photos.home.lan",
  }


@pytest.mark.parametrize(
  "raw, tags",
  [
    ("web", ["web"]),
    ("pangolin,npm", ["pangolin", "npm"]),
    (" a , b ", ["a", "b"]),
    ("none", []),
  ],
)
def test_route_providers_parse_in_order(raw, tags):
  assert parse_route_providers("main", raw) == tags
  if tags:
    assert parse_route_providers("main", format_route_providers(tags)) == tags


@pytest.mark.parametrize(
  "raw, match",
  [
    ("pangolin,none", "cannot be combined"),
    ("none,none", "cannot be combined"),
    ("pangolin,,npm", "empty provider tag"),
    ("npm,npm", "npm listed more than once"),
  ],
)
def test_route_providers_refuse_a_bad_set(raw, match):
  with pytest.raises(ValueError, match=match):
    parse_route_providers("main", raw)


# ── validation ────────────────────────────────────────────────────────────
def test_routes_need_no_subdomain_in_the_manifest():
  errors = _validate_routes(
    _model(
      """
[app]
version = "0.1.0"
network_mode = "open"

[run.main]
image = "alpine:latest"
[run.main.routes]
admin = { port = "8082" }
"""
    )
  )
  assert errors == []


def test_duplicate_route_name_across_units_is_rejected():
  errors = _validate_routes(
    _model(
      """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.a]
image = "alpine:latest"
[run.a.routes]
dash = { port = "8080" }

[run.b]
image = "alpine:latest"
[run.b.routes]
dash = { port = "8081" }
"""
    )
  )
  assert any("dash" in e and "declared more than once" in e for e in errors)


def test_duplicate_route_name_never_reaches_a_spec():
  with pytest.raises(ConfigError, match="declared more than once"):
    _spec(
      """
[app]
version = "0.1.0"
main = "web"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.web]
image = "alpine:latest"
[run.web.routes]
dash = { port = "8080" }

[run.worker]
image = "alpine:latest"
[run.worker.routes]
dash = { port = "8081" }
"""
    )


def test_host_network_mode_forbids_routes():
  errors = _validate_routes(
    _model(
      """
[app]
version = "0.1.0"
network_mode = "host"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
[run.main.routes]
admin = { port = "8082" }
"""
    )
  )
  assert any("host" in e for e in errors)


def test_route_and_port_may_not_share_a_name():
  with pytest.raises(ConfigError, match="declared more than once"):
    _spec(
      """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
[run.main.routes]
dash = { port = "8080" }
[run.main.ports]
dash = { port = "8081/udp" }
"""
    )


# ── schema ────────────────────────────────────────────────────────────────
def test_route_refuses_a_proto():
  with pytest.raises(ConfigError, match=r"\[run.<unit>.ports\]"):
    _spec(
      """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
[run.main.routes]
dns = { port = "53/udp" }
"""
    )


def test_invalid_port_spec_rejected():
  with pytest.raises(ConfigError, match="is not a port number"):
    _spec(
      """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
[run.main.routes]
bad = { port = "not-a-port" }
"""
    )


def test_unknown_scheme_value_rejected():
  with pytest.raises(ConfigError):
    _spec(
      """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
[run.main.routes]
bad = { port = "8080", scheme = "ftp" }
"""
    )


def test_removed_top_level_routes_section_rejected():
  # A top-level [routes] is refused.
  with pytest.raises(ConfigError):
    _spec(
      """
[app]
version = "0.1.0"
network_mode = "open"

[routes]
site = { audience = "web" }
"""
    )


# ── ${routes.<name>} references in [run.*.env] ────────────────────────────
def test_env_may_reference_any_declared_route():
  # Resolving it needs an allocated route; see test_compose.py for the value.
  spec = _spec(
    """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
env = { BASE_URL = "${routes.main}", ADMIN = "${routes.admin}" }
[run.main.routes]
main = { port = "8080" }
admin = { port = "8082" }
"""
  )
  assert spec.run_units["main"].environment["BASE_URL"] == "${routes.main}"
  assert spec.run_units["main"].environment["ADMIN"] == "${routes.admin}"


def test_env_may_reference_a_route_on_another_run_unit():
  spec = _spec(
    """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
env = { PEER = "${routes.api}" }

[run.api]
image = "alpine:latest"
[run.api.routes]
api = { port = "8080" }
"""
  )
  assert spec.run_units["main"].environment["PEER"] == "${routes.api}"


def test_env_reference_to_an_undeclared_route_is_rejected():
  with pytest.raises(ConfigError, match="not a known substitution"):
    _spec(
      """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
env = { BASE_URL = "${routes.nope}" }
"""
    )


def test_env_reference_to_an_unknown_dotted_key_is_rejected():
  with pytest.raises(ConfigError, match="not a known substitution"):
    _spec(
      """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
env = { BASE_URL = "${volumes.data}" }
"""
    )


def test_env_may_reference_klso_keys():
  spec = _spec(
    """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
env = { DOMAIN = "${klso.domain}", VOLS = "${klso.volumes}" }
"""
  )
  assert spec.run_units["main"].environment["DOMAIN"] == "${klso.domain}"
  assert spec.run_units["main"].environment["VOLS"] == "${klso.volumes}"


def test_env_reference_to_an_unknown_klso_key_is_rejected():
  with pytest.raises(ConfigError, match="not a known substitution"):
    _spec(
      """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
env = { HOST = "${klso.host}" }
"""
    )


def _config(tmp_path: Path, route_providers: dict) -> Config:
  return Config(
    config_path=tmp_path / "config.toml",
    kelso_root=tmp_path,
    master_key=master_key_from(TEST_SEED),
    port_base=41000,
    route_address="192.168.1.10",
    default_route_provider="web",
    route_providers={
      NONE_ROUTE_PROVIDER_TAG: RouteProviderEntry(
        kind="noop", domain=PLACEHOLDER_DOMAIN
      ),
      **route_providers,
    },
  )


def _ctx(
  tmp_path: Path,
  route_providers: dict,
  *,
  secrets: dict[str, str] | None = None,
) -> KelsoCtx:
  ctx = KelsoCtx(_config(tmp_path, route_providers))
  for name, value in (secrets or {}).items():
    ctx.kelso_db.set_secret(name, value)
  return ctx


# ── provider dispatch ──────────────────────────────────────────────────────
def test_every_config_kind_has_a_provider():
  assert set(get_args(RouteProviderKind)) == set(PROVIDERS)


def test_required_args_are_checked_against_the_tagged_block():
  class Demanding(RouteProvider):
    KIND = "demanding"
    REQUIRED_ARGS = ("endpoint", "token")

  conf = RouteProviderEntry(
    kind="noop", domain="home.example", args={"endpoint": "http://x", "token": ""}
  )
  # An empty value is as missing as an absent key, and the error names the block.
  with pytest.raises(RouteProviderError, match=r"route_provider.web.args: missing"):
    Demanding.from_config("web", conf, None)


def _npm_provider():
  return NginxProxyManagerRouteProvider(
    endpoint="http://npm.example",
    email="admin@example.com",
    password="test-password",
    kelso_domain="home.example",
    route_address="192.168.1.10",
  )


def test_documented_route_provider_config_constructs(tmp_path):
  ctx = _ctx(
    tmp_path,
    {
      "web": RouteProviderEntry(
        kind="nginx_proxy_manager",
        domain="home.example",
        args={
          "endpoint": "http://npm.example",
          "email": "admin@example.com",
          "password_secret": "npm.password",
        },
      ),
    },
    secrets={"npm.password": "test-password"},
  )

  provider = get_route_provider(ctx, "web")

  assert isinstance(provider, NginxProxyManagerRouteProvider)
  assert provider.email == "admin@example.com"
  assert provider.route_address == "192.168.1.10"
  assert provider.kelso_domain == "home.example"


def test_register_route_requires_wildcard_certificate():
  provider = _npm_provider()
  provider._wildcard_certificate_id = Mock(return_value=None)

  with pytest.raises(RouteProviderError, match="wildcard certificate"):
    provider.register_route(AppID("io.test.photos"), 41000, "photos", "home.example")


def test_register_route_creates_updates_and_refuses_foreign_owner():
  provider = _npm_provider()
  provider._wildcard_certificate_id = Mock(return_value=7)
  provider._request = Mock()
  provider._find_proxy_host = Mock(return_value=None)
  app = AppID("io.test.photos")

  provider.register_route(app, 41000, "photos", "home.example")

  method, path = provider._request.call_args.args
  payload = provider._request.call_args.kwargs["json"]
  assert (method, path) == ("POST", "/api/nginx/proxy-hosts")
  assert payload["domain_names"] == ["photos.home.example"]
  assert payload["forward_scheme"] == "http"
  assert payload["certificate_id"] == 7
  assert payload["ssl_forced"] is True
  assert payload["meta"]["kelso_app"] == app

  provider._request.reset_mock()
  provider._find_proxy_host.return_value = {
    "id": 42,
    "meta": {"kelso_app": app},
  }
  provider.register_route(app, 41001, "photos", "home.example")
  assert provider._request.call_args.args == (
    "PUT",
    "/api/nginx/proxy-hosts/42",
  )

  provider._find_proxy_host.return_value = {
    "id": 43,
    "meta": {"kelso_app": "io.test.other"},
  }
  with pytest.raises(RouteProviderError, match="already owned"):
    provider.register_route(app, 41002, "photos", "home.example")


def test_register_route_forwards_https_scheme():
  provider = _npm_provider()
  provider._wildcard_certificate_id = Mock(return_value=7)
  provider._request = Mock()
  provider._find_proxy_host = Mock(return_value=None)

  provider.register_route(
    AppID("io.test.photos"), 8443, "admin", "home.example", scheme="https"
  )

  payload = provider._request.call_args.kwargs["json"]
  assert payload["forward_scheme"] == "https"
  assert payload["forward_port"] == 8443


def test_unregister_route_deletes_existing_proxy_host():
  provider = _npm_provider()
  provider._request = Mock()
  provider._find_proxy_host = Mock(return_value={"id": 42})

  provider.unregister_route("photos", "home.example")

  provider._request.assert_called_once_with("DELETE", "/api/nginx/proxy-hosts/42")


def test_npm_route_owners_maps_kelso_meta():
  provider = _npm_provider()
  provider._request = Mock(
    return_value=[
      {
        "domain_names": ["photos.home.example"],
        "forward_host": "10.0.0.5",
        "forward_port": 41000,
        "meta": {"kelso_app": "io.test.photos"},
      },
      {
        "domain_names": ["manual.home.example"],
        "forward_host": "10.0.0.5",
        "forward_port": 80,
        "meta": {},
      },
      {
        "domain_names": ["qbt.arr.home.example"],
        "forward_host": "10.0.0.20",
        "forward_port": 9405,
        "meta": {},
      },
      {
        "domain_names": ["other.example.com"],
        "forward_host": "1.2.3.4",
        "forward_port": 443,
        "meta": {"kelso_app": "ignored"},
      },
      {
        "domain_names": ["home.example"],
        "forward_host": "10.0.0.1",
        "forward_port": 80,
        "meta": {},
      },
    ]
  )

  assert provider.route_owners() == {
    "photos": "io.test.photos",
    "manual": None,
  }
  assert provider.list_routes() == [
    ("photos", "10.0.0.5:41000"),
    ("manual", "10.0.0.5:80"),
  ]


def test_config_requires_route_address_for_proxying_providers(tmp_path):
  config = tmp_path / "config.toml"
  config.write_text(
    """
default_route_provider = "web"

[route_provider.web]
kind = "nginx_proxy_manager"
domain = "home.example"
"""
  )
  with pytest.raises(ValueError, match="route_address"):
    load_config_file(config)


def test_config_allows_missing_route_address_when_only_noop(tmp_path):
  config = tmp_path / "config.toml"
  config.write_text(
    """
default_route_provider = "web"

[route_provider.web]
kind = "noop"
domain = "home.example"
"""
  )
  assert not load_config_file(config).route_address


# ── preflight against the route provider ───────────────────────────────────
def _assigned(
  spec, route_name: str, host_port: int = 41000, providers: tuple[str, ...] = ()
) -> AssignedRoute:
  route = spec.routes[route_name]
  return AssignedRoute(
    name=route_name,
    subdomain=route.subdomain(spec.config["subdomain"].default),
    run_unit_name=route.run_unit_name,
    host_port=host_port,
    container_port=route.container_port,
    scheme=route.scheme,
    providers=providers,
  )


def _run_data(
  spec,
  host_ports: dict[str, int] | None = None,
  providers: dict[str, tuple[str, ...]] | None = None,
) -> AppRunData:
  ports = host_ports or {}
  if providers is None:
    providers = {
      name: ("web",) for name, route in spec.routes.items() if not route.admin
    }
  assigned = {
    name: _assigned(spec, name, ports.get(name, 41000 + i), providers.get(name, ()))
    for i, name in enumerate(spec.routes)
  }
  config = SimpleNamespace(
    provider_domain=lambda tag: (
      "home.example" if tag and tag != "none" else PLACEHOLDER_DOMAIN
    ),
    link_address="localhost",
  )
  return AppRunData(
    app=spec.app,
    run_path=Path("/tmp/unused"),
    app_domain=f"{spec.config['subdomain'].default}.home.example",
    volume_links={},
    config_values={},
    routes=assigned,
    route_urls=_route_urls(assigned, config),
    host_mounts=(),
    issues=(),
    network_mode=spec.network_mode,
  )


def _web_spec(app_id: str, subdomain: str):
  return _spec(
    f"""
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = {{ default = "{subdomain}" }}

[run.main]
image = "alpine:latest"
[run.main.routes]
main = {{ port = "8080" }}
""",
    app_id,
  )


def _preflight_with(provider, spec):
  store = SimpleNamespace(
    list_route_assignments=lambda: {"main": ["web"]},
  )
  ctx = SimpleNamespace(
    config=SimpleNamespace(
      provider_domain=lambda tag: "home.example",
      route_providers={"web": {"kind": "noop", "domain": "home.example"}},
    ),
    kelso_db=lambda: None,
    app_store=lambda _app: store,
  )
  with patch("kelso.lib.lifecycle.loading.get_route_provider", return_value=provider):
    preflight_app_routes(_run_data(spec), ctx)


def test_preflight_allows_free_and_own_routes():
  provider = NoopRouteProvider()
  provider.register_route(AppID("flame"), 41000, "flame", "home.example")
  _preflight_with(provider, _web_spec("flame", "flame"))
  _preflight_with(NoopRouteProvider(), _web_spec("fresh", "fresh"))


def test_preflight_refuses_foreign_owner():
  provider = NoopRouteProvider()
  provider.register_route(AppID("first"), 41000, "shared", "home.example")
  with pytest.raises(RouteProviderError, match="already owned by app 'first'"):
    _preflight_with(provider, _web_spec("second", "shared"))


def test_noop_first_publisher_wins():
  provider = NoopRouteProvider()
  provider.register_route(AppID("first"), 41000, "photos", "home.example")
  with pytest.raises(RouteProviderError, match="already owned"):
    provider.register_route(AppID("second"), 41001, "photos", "home.example")
  provider.register_route(AppID("first"), 41002, "photos", "home.example")
  assert provider.routes["photos"] == ":41002"


# ── cloudflare tunnel ──────────────────────────────────────────────────────
TUNNEL = "8a7b6c5d-4e3f-2a1b-0c9d-8e7f6a5b4c3d"


class _FakeCloudflare:
  def __init__(self, ingress=None, records=None):
    self.config = {"ingress": [*(ingress or []), {"service": "http_status:404"}]}
    self.records = list(records or [])
    self.calls: list[tuple[str, str]] = []

  def __call__(self, method: str, path: str, **kwargs):
    self.calls.append((method, path))
    json_body = kwargs.get("json") or {}
    if path.endswith("/configurations"):
      if method == "PUT":
        self.config = json_body["config"]
        return None
      return {"config": self.config}
    if path == "/zones":
      return [{"id": "zone-1"}]
    if path.endswith("/dns_records"):
      if method == "POST":
        self.records.append({"id": "rec-new", **json_body})
        return json_body
      name = kwargs["params"]["name"]
      return [r for r in self.records if r["name"] == name]
    if "/dns_records/" in path:
      record_id = path.rsplit("/", 1)[1]
      if method == "DELETE":
        self.records = [r for r in self.records if r["id"] != record_id]
        return None
      for record in self.records:
        if record["id"] == record_id:
          record.update(json_body)
      return json_body
    return {}

  @property
  def ingress(self) -> list[dict]:
    return self.config["ingress"]


def _cf_provider(api=None):
  provider = CloudflareTunnelRouteProvider(
    account_id="acct-1",
    tunnel_id=TUNNEL,
    api_token="cf-token",
    kelso_domain="home.example",
    route_address="192.168.1.10",
  )
  provider._request = api or _FakeCloudflare()
  return provider


def test_documented_cloudflare_config_constructs(tmp_path):
  ctx = _ctx(
    tmp_path,
    {
      "cf": RouteProviderEntry(
        kind="cloudflare_tunnel",
        domain="home.example",
        args={
          "account_id": "acct-1",
          "tunnel_id": TUNNEL,
          "api_token_secret": "cf.api_token",
        },
      ),
    },
    secrets={"cf.api_token": "cf-token"},
  )

  provider = get_route_provider(ctx, "cf")

  assert isinstance(provider, CloudflareTunnelRouteProvider)
  assert provider.tunnel_id == TUNNEL
  assert provider.route_address == "192.168.1.10"
  assert provider.kelso_domain == "home.example"


def test_cloudflare_register_adds_ingress_rule_and_proxied_cname():
  api = _FakeCloudflare(ingress=[{"hostname": "other.home.example", "service": "x"}])
  provider = _cf_provider(api)

  provider.register_route(AppID("io.test.photos"), 41000, "photos", "home.example")

  # The new rule lands before the catch-all, and the unrelated one is kept.
  assert api.ingress == [
    {"hostname": "other.home.example", "service": "x"},
    {
      "hostname": "photos.home.example",
      "service": "http://192.168.1.10:41000",
    },
    {"service": "http_status:404"},
  ]
  [record] = api.records
  assert record["type"] == "CNAME"
  assert record["content"] == f"{TUNNEL}.cfargotunnel.com"
  assert record["proxied"] is True
  assert record["comment"] == "kelso:io.test.photos"


def test_cloudflare_register_replaces_its_own_rule_and_record():
  api = _FakeCloudflare(
    ingress=[{"hostname": "photos.home.example", "service": "http://old:1"}],
    records=[
      {
        "id": "rec-1",
        "name": "photos.home.example",
        "comment": "kelso:io.test.photos",
      }
    ],
  )
  provider = _cf_provider(api)

  provider.register_route(
    AppID("io.test.photos"), 8443, "photos", "home.example", scheme="https"
  )

  assert api.ingress == [
    {"hostname": "photos.home.example", "service": "https://192.168.1.10:8443"},
    {"service": "http_status:404"},
  ]
  assert ("PUT", "/zones/zone-1/dns_records/rec-1") in api.calls
  assert len(api.records) == 1


def test_cloudflare_register_refuses_a_hostname_it_does_not_own():
  api = _FakeCloudflare(
    records=[
      {"id": "rec-1", "name": "photos.home.example", "comment": "kelso:io.test.other"}
    ]
  )
  provider = _cf_provider(api)

  with pytest.raises(RouteProviderError, match="already owned by app 'io.test.other'"):
    provider.register_route(AppID("io.test.photos"), 41000, "photos", "home.example")

  # Refused before the tunnel config was touched.
  assert api.ingress == [{"service": "http_status:404"}]


def test_cloudflare_register_refuses_a_record_with_no_kelso_comment():
  api = _FakeCloudflare(
    records=[{"id": "rec-1", "name": "photos.home.example", "comment": ""}]
  )
  provider = _cf_provider(api)

  with pytest.raises(RouteProviderError, match="non-Kelso proxy host"):
    provider.register_route(AppID("io.test.photos"), 41000, "photos", "home.example")


def test_cloudflare_unregister_drops_the_rule_and_its_own_record():
  api = _FakeCloudflare(
    ingress=[
      {"hostname": "photos.home.example", "service": "http://192.168.1.10:41000"},
      {"hostname": "other.home.example", "service": "x"},
    ],
    records=[
      {
        "id": "rec-1",
        "name": "photos.home.example",
        "comment": "kelso:io.test.photos",
      }
    ],
  )
  provider = _cf_provider(api)

  provider.unregister_route("photos", "home.example")

  assert api.ingress == [
    {"hostname": "other.home.example", "service": "x"},
    {"service": "http_status:404"},
  ]
  assert api.records == []


def test_cloudflare_unregister_leaves_a_foreign_dns_record_alone():
  api = _FakeCloudflare(
    ingress=[{"hostname": "photos.home.example", "service": "http://x:1"}],
    records=[{"id": "rec-1", "name": "photos.home.example", "comment": "hand made"}],
  )
  provider = _cf_provider(api)

  provider.unregister_route("photos", "home.example")

  assert api.ingress == [{"service": "http_status:404"}]
  assert len(api.records) == 1
  assert not any(method == "DELETE" for method, _ in api.calls)


def test_cloudflare_routes_and_owners_cover_only_the_kelso_domain():
  api = _FakeCloudflare(
    ingress=[
      {"hostname": "photos.home.example", "service": "http://192.168.1.10:41000"},
      {"hostname": "manual.home.example", "service": "http://10.0.0.9:80"},
      {"hostname": "qbt.arr.home.example", "service": "http://10.0.0.20:9405"},
      {"hostname": "other.example.com", "service": "http://1.2.3.4:443"},
      {"hostname": "home.example", "service": "http://10.0.0.1:80"},
    ],
    records=[
      {
        "id": "rec-1",
        "name": "photos.home.example",
        "comment": "kelso:io.test.photos",
      },
      {"id": "rec-2", "name": "manual.home.example", "comment": "hand made"},
    ],
  )
  provider = _cf_provider(api)

  assert provider.list_routes() == [
    ("photos", "http://192.168.1.10:41000"),
    ("manual", "http://10.0.0.9:80"),
  ]
  assert provider.route_owners() == {"photos": "io.test.photos", "manual": None}


def test_cloudflare_zone_is_looked_up_once_by_domain():
  api = _FakeCloudflare()
  provider = _cf_provider(api)

  assert provider.zone_id() == "zone-1"
  assert provider.zone_id() == "zone-1"
  assert [path for _, path in api.calls].count("/zones") == 1


def test_cloudflare_missing_zone_names_the_domain():
  provider = _cf_provider()
  provider._request = Mock(return_value=[])

  with pytest.raises(RouteProviderError, match="no zone 'home.example'"):
    provider.zone_id()


def _cf_validate(tunnel: dict) -> list[str]:
  provider = _cf_provider()
  provider._request = Mock(
    side_effect=lambda method, path, **kw: (
      [{"id": "zone-1"}] if path == "/zones" else tunnel
    )
  )
  return provider.validate()


def test_cloudflare_validate_accepts_a_healthy_tunnel():
  assert _cf_validate({"status": "healthy", "remote_config": True}) == []


def test_cloudflare_validate_reports_a_tunnel_with_no_connector():
  [error] = _cf_validate({"status": "down", "connections": [], "remote_config": True})
  assert "is down" in error
  assert "kelso start cloudflared" in error

  [error] = _cf_validate({"connections": []})
  assert "not connected" in error


def test_cloudflare_validate_reports_a_locally_managed_tunnel():
  [error] = _cf_validate({"status": "healthy", "remote_config": False})
  assert "locally managed" in error


def test_cloudflare_validate_refuses_a_loopback_route_address():
  provider = CloudflareTunnelRouteProvider(
    account_id="acct-1",
    tunnel_id=TUNNEL,
    api_token="cf-token",
    kelso_domain="home.example",
    route_address="localhost",
  )
  provider._request = Mock(
    side_effect=lambda method, path, **kw: (
      [{"id": "zone-1"}]
      if path == "/zones"
      else {"status": "healthy", "remote_config": True}
    )
  )

  [error] = provider.validate()
  assert "means the container itself" in error


def test_start_refuses_a_subdomain_a_running_app_holds(kelso_env):
  assert kelso_env.run("start", "routes-demo").returncode == 0
  assert kelso_env.run("config", "ports-demo", "subdomain=photos").returncode == 0

  refused = kelso_env.run("start", "ports-demo")
  assert refused.returncode == 1
  assert (
    "cannot start: routes-demo is running with subdomain admin-photos."
  ) in refused.stderr
  assert "`kelso config ports-demo subdomain=<label>`" in refused.stderr


def test_a_stopped_app_does_not_hold_its_subdomain(kelso_env):
  assert kelso_env.run("start", "routes-demo").returncode == 0
  assert kelso_env.run("stop", "routes-demo").returncode == 0
  assert kelso_env.run("config", "ports-demo", "subdomain=photos").returncode == 0

  started = kelso_env.run("start", "ports-demo")
  assert started.returncode == 0, started.stderr
