import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import Mock, patch

import pytest
import tomlkit

from kelso.lib.apps import AppID
from kelso.lib.config import (
  PLACEHOLDER_DOMAIN,
  GatewayProviderEntry,
  GatewayProviderKind,
  format_gateway_providers,
  load_config_file,
  parse_gateway_providers,
)
from kelso.lib.gateways import (
  PROVIDERS,
  CloudflareTunnelGatewayProvider,
  GatewayProvider,
  GatewayProviderError,
  NoopGatewayProvider,
  RouteSpec,
  get_gateway_provider,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import Manifest, Scheme, _validate_routes
from kelso.lib.run_layout import (
  AssignedRoute,
  _route_urls,
  provider_route_urls,
)
from kelso.lib.spec import AppSpec
from kelso.operations.routes import (
  assigned_routes,
  preflight_app_routes,
)
from tests.conftest import write_test_seed


def _model(body: str) -> Manifest:
  return Manifest.model_validate(tomllib.loads(body))


def _spec(body: str, app_id: str = "io.test.example"):
  return AppSpec.from_bytes(body.encode(), AppID(app_id), Path("manifest.toml"))


HEAD = """
[app]
version = "0.1.0"
network_mode = "open"

[adv_config]
subdomain = { default = "photos" }

[run.main]
image = "alpine:latest"
"""

ROUTES = f"""{HEAD}
[run.main.routes]
main    = {{ port = "8080" }}
api     = {{ port = "8081" }}
admin   = {{ port = "8082", admin = true }}
default = {{ port = "8083", admin = true }}

[run.main.ports]
metrics = {{ port = "9090:9091/udp" }}
"""


def _two_units(web_route: str, worker_route: str) -> str:
  return f"""
[app]
version = "0.1.0"
main = "web"
network_mode = "open"

[adv_config]
subdomain = {{ default = "photos" }}

[run.web]
image = "alpine:latest"
[run.web.routes]
{web_route}

[run.worker]
image = "alpine:latest"
[run.worker.routes]
{worker_route}
"""


DUPLICATE_ROUTE = _two_units('dash = { port = "8080" }', 'dash = { port = "8081" }')


def _routes(routes: str) -> str:
  return f"{HEAD}[run.main.routes]\n{routes}\n"


def _env(**values: str) -> str:
  pairs = ", ".join(f'{name} = "{value}"' for name, value in values.items())
  return f"{HEAD}env = {{ {pairs} }}\n"


@pytest.mark.parametrize(
  "name, admin",
  [("main", False), ("api", False), ("admin", True), ("default", True)],
)
def test_admin_is_false_unless_declared(name, admin):
  assert _spec(ROUTES).routes[name].admin is admin


def test_scheme_https_resolved():
  spec = _spec(
    _routes(
      'main  = { port = "8080" }\nadmin = { port = "8443:8443", scheme = "https" }'
    )
  )
  assert spec.routes["main"].scheme == "http"
  assert spec.routes["admin"].scheme == "https"


@pytest.mark.parametrize(
  "name, subdomain",
  [("main", "photos"), ("api", "api-photos"), ("admin", "admin-photos")],
  ids=["primary is bare", "named is prefixed", "admin is prefixed"],
)
def test_route_subdomain(name, subdomain):
  assert _spec(ROUTES).routes[name].subdomain("photos") == subdomain


def test_port_spec_parsed_onto_route():
  spec = _spec(ROUTES)
  main = spec.routes["main"]
  assert (main.host_port, main.container_port) == (-1, 8080)
  assert main.needs_allocation is True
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
  assert set(spec.run_units["main"].routes) == {"main", "api", "admin", "default"}
  assert set(spec.run_units["main"].ports) == {"metrics"}


def test_routes_across_multiple_run_units():
  spec = _spec(_two_units('main = { port = "8080" }', 'metrics = { port = "9090" }'))
  assert spec.routes["main"].run_unit_name == "web"
  assert spec.routes["metrics"].run_unit_name == "worker"


def test_assigned_routes_skip_unassigned_and_keep_primary_first():
  spec = _spec(ROUTES)
  routes = {
    "main": _assigned(spec, "main", providers=("cf", "lan")),
    "api": _assigned(spec, "api"),
  }
  config = SimpleNamespace(provider_domain=lambda tag: f"{tag}.example")
  assigned = assigned_routes(spec, routes, config)
  assert [(route.name, tag) for tag, route in assigned] == [
    ("main", "cf"),
    ("main", "lan"),
  ]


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
  domains = {"cf": "example.com", "lan": "home.lan"}
  config = SimpleNamespace(
    provider_domain=lambda tag: domains.get(tag, PLACEHOLDER_DOMAIN),
  )
  for order, url in [
    (("cf", "lan"), "https://photos.example.com"),
    (("lan",), "https://photos.home.lan"),
  ]:
    route = _assigned(spec, "main", providers=order)
    assert _route_urls({"main": route}, config) == {"main": url}
    assert route.primary_provider == order[0]
  both = _assigned(spec, "main", providers=("cf", "lan"))
  assert provider_route_urls(both, config) == {
    "cf": "https://photos.example.com",
    "lan": "https://photos.home.lan",
  }


def test_a_route_record_loads_as_it_was_saved():
  spec = _spec(ROUTES)
  both = _assigned(spec, "main", providers=("a", "b"))
  assert AssignedRoute.from_record(json.loads(json.dumps(both.record()))) == both


@pytest.mark.parametrize(
  "raw, tags",
  [
    ("web", ["web"]),
    ("cf,lan", ["cf", "lan"]),
    (" a , b ", ["a", "b"]),
    ("none", []),
  ],
)
def test_gateway_providers_parse_in_order(raw, tags):
  assert parse_gateway_providers("main", raw) == tags
  if tags:
    assert parse_gateway_providers("main", format_gateway_providers(tags)) == tags


@pytest.mark.parametrize(
  "raw, match",
  [
    ("cf,none", "cannot be combined"),
    ("none,none", "cannot be combined"),
    ("cf,,lan", "empty provider tag"),
    ("lan,lan", "lan listed more than once"),
  ],
)
def test_gateway_providers_refuse_a_bad_set(raw, match):
  with pytest.raises(ValueError, match=match):
    parse_gateway_providers("main", raw)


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


@pytest.mark.parametrize(
  "manifest, match",
  [
    (DUPLICATE_ROUTE, "dash.*declared more than once"),
    (
      _routes('admin = { port = "8082" }').replace('"open"', '"host"'),
      "network_mode 'host' forbids",
    ),
    (
      _routes(
        'dash = { port = "8080" }\n[run.main.ports]\ndash = { port = "8081/udp" }'
      ),
      "declared more than once",
    ),
    (_routes('dns = { port = "53/udp" }'), r"\[run.<unit>.ports\]"),
    (_routes('bad = { port = "not-a-port" }'), "is not a port number"),
    (_routes('bad = { port = "8080", scheme = "ftp" }'), None),
    (
      '[app]\nversion = "0.1.0"\nnetwork_mode = "open"\n\n'
      '[routes]\nsite = { audience = "web" }\n',
      None,
    ),
    (_env(BASE_URL="${routes.nope}"), "not a known substitution"),
    (_env(BASE_URL="${volumes.data}"), "not a known substitution"),
    (_env(HOST="${klso.host}"), "not a known substitution"),
  ],
  ids=[
    "route name on two units",
    "route in host network mode",
    "route and port share a name",
    "route with a proto",
    "port that is not a number",
    "unknown scheme",
    "removed top-level routes section",
    "env names an undeclared route",
    "env names an unknown dotted key",
    "env names an unknown klso key",
  ],
)
def test_a_bad_manifest_never_reaches_a_spec(manifest, match):
  with pytest.raises(ValueError, match=match):
    _spec(manifest)


@pytest.mark.parametrize(
  "env, rest",
  [
    (
      {"BASE_URL": "${routes.main}", "ADMIN": "${routes.admin}"},
      '[run.main.routes]\nmain = { port = "8080" }\nadmin = { port = "8082" }',
    ),
    (
      {"PEER": "${routes.api}"},
      '[run.api]\nimage = "alpine:latest"\n[run.api.routes]\napi = { port = "8080" }',
    ),
    ({"DOMAIN": "${klso.domain}", "VOLS": "${klso.volumes}"}, ""),
  ],
  ids=["any declared route", "a route on another run unit", "klso keys"],
)
def test_env_may_reference(env, rest):
  spec = _spec(f"{_env(**env)}{rest}\n")
  assert spec.run_units["main"].environment.items() >= env.items()


def _ctx(
  tmp_path: Path,
  gateway_providers: dict,
  *,
  secrets: dict[str, str] | None = None,
) -> KelsoCtx:
  config_path = tmp_path / "config.toml"
  config_path.write_text(
    tomlkit.dumps(
      {
        "route_address": "192.168.1.10",
        "gateway_provider": {
          tag: entry.model_dump() for tag, entry in gateway_providers.items()
        },
      }
    )
  )
  (tmp_path / "conf").mkdir(exist_ok=True)
  write_test_seed(tmp_path / "conf" / "master.key")
  ctx = KelsoCtx(load_config_file(config_path))
  with ctx.kelso_lock("test") as db:
    for name, value in (secrets or {}).items():
      db.set_secret(name, value)
  return ctx


def test_every_config_kind_has_a_provider():
  assert set(get_args(GatewayProviderKind)) == set(PROVIDERS)


def test_required_args_are_checked_against_the_tagged_block():
  class Demanding(GatewayProvider):
    KIND = "demanding"
    REQUIRED_ARGS = ("endpoint", "token")

  conf = GatewayProviderEntry(
    kind="noop", domain="home.example", args={"endpoint": "http://x", "token": ""}
  )
  with pytest.raises(GatewayProviderError, match=r"gateway_provider.web.args: missing"):
    Demanding._args("web", conf)

  conf.args["token"] = "t"
  args = Demanding._args("web", conf)
  assert args == {"endpoint": "http://x", "token": "t"}
  # A copy, so from_config can pop resolved args without touching the config.
  assert args is not conf.args


PHOTOS = AppID("io.test.photos")


def _route(port: int = 41000, subdomain: str = "photos", **kwargs) -> RouteSpec:
  return RouteSpec(PHOTOS, port, subdomain, "home.example", **kwargs)


def _check_published_routes(provider):
  published = provider.published_routes()
  assert {r.subdomain: r.app for r in published} == {
    "photos": "io.test.photos",
    "manual": None,
  }
  assert [(r.subdomain, r.destination) for r in published] == provider.list_routes()


def test_config_requires_route_address_for_proxying_providers(tmp_path):
  config = tmp_path / "config.toml"
  config.write_text(
    """
default_gateway_provider = "web"

[gateway_provider.web]
kind = "cloudflare_tunnel"
domain = "home.example"
"""
  )
  with pytest.raises(ValueError, match="route_address"):
    load_config_file(config)


def test_config_allows_missing_route_address_when_only_noop(tmp_path):
  config = tmp_path / "config.toml"
  config.write_text(
    """
default_gateway_provider = "web"

[gateway_provider.web]
kind = "noop"
domain = "home.example"
"""
  )
  assert not load_config_file(config).route_address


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
  config = SimpleNamespace(provider_domain=lambda tag: "home.example")
  routes = {"main": _assigned(spec, "main", providers=("web",))}
  with patch("kelso.operations.routes.get_gateway_provider", return_value=provider):
    preflight_app_routes(assigned_routes(spec, routes, config), SimpleNamespace())


def test_preflight_allows_free_and_own_routes():
  provider = NoopGatewayProvider()
  provider.register_route(RouteSpec(AppID("flame"), 41000, "flame", "home.example"))
  _preflight_with(provider, _web_spec("flame", "flame"))
  _preflight_with(NoopGatewayProvider(), _web_spec("fresh", "fresh"))


def test_preflight_refuses_foreign_owner():
  provider = NoopGatewayProvider()
  provider.register_route(RouteSpec(AppID("first"), 41000, "shared", "home.example"))
  with pytest.raises(GatewayProviderError, match="already owned by app 'first'"):
    _preflight_with(provider, _web_spec("second", "shared"))


def test_noop_first_publisher_wins():
  provider = NoopGatewayProvider()
  provider.register_route(RouteSpec(AppID("first"), 41000, "photos", "home.example"))
  with pytest.raises(GatewayProviderError, match="already owned"):
    provider.register_route(RouteSpec(AppID("second"), 41001, "photos", "home.example"))
  provider.register_route(RouteSpec(AppID("first"), 41002, "photos", "home.example"))
  assert provider.routes["photos"] == ":41002"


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


def _cf_provider(api=None, route_address: str = "192.168.1.10"):
  provider = CloudflareTunnelGatewayProvider(
    account_id="acct-1",
    tunnel_id=TUNNEL,
    api_token="cf-token",
    kelso_domain="home.example",
    route_address=route_address,
  )
  provider._request = api or _FakeCloudflare()
  return provider


def _record(comment: str, subdomain: str = "photos", record_id: str = "rec-1") -> dict:
  return {"id": record_id, "name": f"{subdomain}.home.example", "comment": comment}


def test_documented_cloudflare_config_constructs(tmp_path):
  ctx = _ctx(
    tmp_path,
    {
      "cf": GatewayProviderEntry(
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

  provider = get_gateway_provider(ctx, "cf")

  assert isinstance(provider, CloudflareTunnelGatewayProvider)
  assert provider.tunnel_id == TUNNEL
  assert provider.route_address == "192.168.1.10"
  assert provider.kelso_domain == "home.example"


def test_cloudflare_register_adds_ingress_rule_and_proxied_cname():
  api = _FakeCloudflare(ingress=[{"hostname": "other.home.example", "service": "x"}])
  provider = _cf_provider(api)

  provider.register_route(_route())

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
    records=[_record("kelso:io.test.photos")],
  )
  provider = _cf_provider(api)

  provider.register_route(_route(8443, "photos", scheme=Scheme.HTTPS))

  assert api.ingress == [
    {"hostname": "photos.home.example", "service": "https://192.168.1.10:8443"},
    {"service": "http_status:404"},
  ]
  assert ("PUT", "/zones/zone-1/dns_records/rec-1") in api.calls
  assert len(api.records) == 1


@pytest.mark.parametrize(
  "comment, match",
  [
    ("kelso:io.test.other", "already owned by app 'io.test.other'"),
    ("", "non-Kelso proxy host"),
  ],
)
def test_cloudflare_register_refuses_a_hostname_it_does_not_own(comment, match):
  api = _FakeCloudflare(records=[_record(comment)])
  provider = _cf_provider(api)

  with pytest.raises(GatewayProviderError, match=match):
    provider.register_route(_route())

  assert api.ingress == [{"service": "http_status:404"}]


def test_cloudflare_unregister_drops_the_rule_and_its_own_record():
  api = _FakeCloudflare(
    ingress=[
      {"hostname": "photos.home.example", "service": "http://192.168.1.10:41000"},
      {"hostname": "other.home.example", "service": "x"},
    ],
    records=[_record("kelso:io.test.photos")],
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
    records=[_record("hand made")],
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
      _record("kelso:io.test.photos"),
      _record("hand made", "manual", "rec-2"),
    ],
  )
  provider = _cf_provider(api)

  assert provider.list_routes() == [
    ("photos", "http://192.168.1.10:41000"),
    ("manual", "http://10.0.0.9:80"),
  ]
  assert provider.route_owners() == {"photos": "io.test.photos", "manual": None}
  _check_published_routes(provider)


def test_cloudflare_zone_is_looked_up_once_by_domain():
  api = _FakeCloudflare()
  provider = _cf_provider(api)

  assert provider.zone_id() == "zone-1"
  assert provider.zone_id() == "zone-1"
  assert [path for _, path in api.calls].count("/zones") == 1


def test_cloudflare_missing_zone_names_the_domain():
  provider = _cf_provider()
  provider._request = Mock(return_value=[])

  with pytest.raises(GatewayProviderError, match="no zone 'home.example'"):
    provider.zone_id()


HEALTHY = {"status": "healthy", "remote_config": True}


def _cf_validate(tunnel: dict, route_address: str = "192.168.1.10") -> list[str]:
  provider = _cf_provider(route_address=route_address)
  provider._request = Mock(
    side_effect=lambda method, path, **kw: (
      [{"id": "zone-1"}] if path == "/zones" else tunnel
    )
  )
  return provider.validate()


def test_cloudflare_validate_accepts_a_healthy_tunnel():
  assert _cf_validate(HEALTHY) == []


@pytest.mark.parametrize(
  "tunnel, route_address, fragments",
  [
    (
      {"status": "down", "connections": [], "remote_config": True},
      "192.168.1.10",
      ["is down", "kelso start cloudflared"],
    ),
    ({"connections": []}, "192.168.1.10", ["not connected"]),
    ({**HEALTHY, "remote_config": False}, "192.168.1.10", ["locally managed"]),
    (HEALTHY, "localhost", ["means the container itself"]),
  ],
  ids=[
    "tunnel down",
    "no connector",
    "locally managed tunnel",
    "loopback route address",
  ],
)
def test_cloudflare_validate_reports(tunnel, route_address, fragments):
  [error] = _cf_validate(tunnel, route_address)
  for fragment in fragments:
    assert fragment in error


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
