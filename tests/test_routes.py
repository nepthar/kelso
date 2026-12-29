import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import Mock, patch

import pytest
import requests

from kelso.lib.apps import AppID
from kelso.lib.config import (
  NONE_GATEWAY_PROVIDER_TAG,
  PLACEHOLDER_DOMAIN,
  Config,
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
  NginxProxyManagerGatewayProvider,
  NoopGatewayProvider,
  PangolinGatewayProvider,
  RouteSpec,
  get_gateway_provider,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import ConfigError, Manifest, Scheme, _validate_routes
from kelso.lib.recovery import master_key_from
from kelso.lib.run_layout import (
  AppRunData,
  AssignedRoute,
  _route_urls,
  provider_route_urls,
)
from kelso.lib.spec import AppSpec
from kelso.operations.routes import (
  assigned_routes,
  preflight_app_routes,
  register_app_routes,
)
from tests.conftest import TEST_SEED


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
    provider_domain=lambda tag: domains.get(tag, PLACEHOLDER_DOMAIN),
  )
  for order, url in [
    (("pangolin", "npm"), "https://photos.example.com"),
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


def test_a_route_record_from_before_multiple_providers_still_loads():
  spec = _spec(ROUTES)
  record = _assigned(spec, "main").record()
  del record["providers"]
  assert AssignedRoute.from_record({**record, "provider": "web"}).providers == ("web",)
  none = AssignedRoute.from_record({**record, "provider": NONE_GATEWAY_PROVIDER_TAG})
  assert none.providers == ()
  assert none.primary_provider == NONE_GATEWAY_PROVIDER_TAG
  both = _assigned(spec, "main", providers=("a", "b"))
  assert AssignedRoute.from_record(json.loads(json.dumps(both.record()))) == both


@pytest.mark.parametrize(
  "raw, tags",
  [
    ("web", ["web"]),
    ("pangolin,npm", ["pangolin", "npm"]),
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
    ("pangolin,none", "cannot be combined"),
    ("none,none", "cannot be combined"),
    ("pangolin,,npm", "empty provider tag"),
    ("npm,npm", "npm listed more than once"),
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


def test_duplicate_route_name_across_units_is_rejected():
  errors = _validate_routes(_model(DUPLICATE_ROUTE))
  assert any("dash" in e and "declared more than once" in e for e in errors)


def test_host_network_mode_forbids_routes():
  manifest = _routes('admin = { port = "8082" }').replace('"open"', '"host"')
  errors = _validate_routes(_model(manifest))
  assert any("host" in e for e in errors)


@pytest.mark.parametrize(
  "manifest, match",
  [
    (DUPLICATE_ROUTE, "declared more than once"),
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
  with pytest.raises(ConfigError, match=match):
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


def _config(tmp_path: Path, gateway_providers: dict) -> Config:
  return Config(
    config_path=tmp_path / "config.toml",
    kelso_root=tmp_path,
    master_key=master_key_from(TEST_SEED),
    port_base=41000,
    route_address="192.168.1.10",
    default_gateway_provider="web",
    gateway_providers={
      NONE_GATEWAY_PROVIDER_TAG: GatewayProviderEntry(
        kind="noop", domain=PLACEHOLDER_DOMAIN
      ),
      **gateway_providers,
    },
  )


def _ctx(
  tmp_path: Path,
  gateway_providers: dict,
  *,
  secrets: dict[str, str] | None = None,
) -> KelsoCtx:
  ctx = KelsoCtx(_config(tmp_path, gateway_providers))
  for name, value in (secrets or {}).items():
    ctx.kelso_db.set_secret(name, value)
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


def _npm_provider():
  return NginxProxyManagerGatewayProvider(
    endpoint="http://npm.example",
    email="admin@example.com",
    password="test-password",
    kelso_domain="home.example",
    route_address="192.168.1.10",
  )


def test_documented_gateway_provider_config_constructs(tmp_path):
  ctx = _ctx(
    tmp_path,
    {
      "web": GatewayProviderEntry(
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

  match get_gateway_provider(ctx, "web"):
    case NginxProxyManagerGatewayProvider() as provider:
      assert provider.email == "admin@example.com"
      assert provider.route_address == "192.168.1.10"
      assert provider.kelso_domain == "home.example"
    case other:
      pytest.fail(repr(other))


def test_register_route_requires_wildcard_certificate():
  provider = _npm_provider()
  provider._wildcard_certificate_id = Mock(return_value=None)

  with pytest.raises(GatewayProviderError, match="wildcard certificate"):
    provider.register_route(_route())


def test_register_route_creates_updates_and_refuses_foreign_owner():
  provider = _npm_provider()
  provider._wildcard_certificate_id = Mock(return_value=7)
  provider._request = Mock()
  provider._find_proxy_host = Mock(return_value=None)

  provider.register_route(_route())

  method, path = provider._request.call_args.args
  payload = provider._request.call_args.kwargs["json"]
  assert (method, path) == ("POST", "/api/nginx/proxy-hosts")
  assert payload["domain_names"] == ["photos.home.example"]
  assert payload["forward_scheme"] == "http"
  assert payload["certificate_id"] == 7
  assert payload["ssl_forced"] is True
  assert payload["meta"]["kelso_app"] == PHOTOS

  provider._request.reset_mock()
  provider._find_proxy_host.return_value = {
    "id": 42,
    "meta": {"kelso_app": PHOTOS},
  }
  provider.register_route(_route(41001))
  assert provider._request.call_args.args == (
    "PUT",
    "/api/nginx/proxy-hosts/42",
  )

  provider._find_proxy_host.return_value = {
    "id": 43,
    "meta": {"kelso_app": "io.test.other"},
  }
  with pytest.raises(GatewayProviderError, match="already owned"):
    provider.register_route(_route(41002))


def test_register_route_forwards_https_scheme():
  provider = _npm_provider()
  provider._wildcard_certificate_id = Mock(return_value=7)
  provider._request = Mock()
  provider._find_proxy_host = Mock(return_value=None)

  provider.register_route(_route(8443, "admin", scheme=Scheme.HTTPS))

  payload = provider._request.call_args.kwargs["json"]
  assert payload["forward_scheme"] == "https"
  assert payload["forward_port"] == 8443


def test_unregister_route_deletes_existing_proxy_host():
  provider = _npm_provider()
  provider._request = Mock()
  provider._find_proxy_host = Mock(return_value={"id": 42})

  provider.unregister_route("photos", "home.example")

  provider._request.assert_called_once_with("DELETE", "/api/nginx/proxy-hosts/42")


def _check_published_routes(provider):
  published = provider.published_routes()
  assert {r.subdomain: r.app for r in published} == {
    "photos": "io.test.photos",
    "manual": None,
  }
  assert [(r.subdomain, r.destination) for r in published] == provider.list_routes()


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
  _check_published_routes(provider)
  assert provider.list_routes() == [
    ("photos", "10.0.0.5:41000"),
    ("manual", "10.0.0.5:80"),
  ]


SITE = "substantial-atractaspis-branchi"


POLICY = "closed-spea-hammondii"


def _pangolin_provider(
  site: str = SITE,
  resolved: int | None = 3,
  shared_policy: str | None = None,
  endpoint: str = "https://pangolin.example:3003",
):
  provider = PangolinGatewayProvider(
    endpoint=endpoint,
    api_key="test-key",
    org_id="acme",
    site=site,
    kelso_domain="home.example",
    route_address="192.168.1.10",
    shared_policy=shared_policy,
  )
  provider._resolved_site_id = resolved
  return provider


def _pangolin_ctx(tmp_path: Path, args: dict[str, str]):
  secrets = {}
  if secret := args.get("api_key_secret"):
    secrets[secret] = "test-key"
  return _ctx(
    tmp_path,
    {"web": GatewayProviderEntry(kind="pangolin", domain="home.example", args=args)},
    secrets=secrets,
  )


PANGOLIN_ARGS = {
  "endpoint": "https://pangolin.example:3003",
  "org_id": "acme",
  "site": SITE,
  "api_key_secret": "pangolin.api_key",
}


def _own_resource(**extra):
  return {
    "resourceId": 12,
    "name": f"kelso:{PHOTOS}",
    "fullDomain": "photos.home.example",
    "targets": [{"targetId": 99}],
    **extra,
  }


def test_pangolin_config_constructs(tmp_path):
  match get_gateway_provider(_pangolin_ctx(tmp_path, PANGOLIN_ARGS), "web"):
    case PangolinGatewayProvider() as provider:
      assert provider.org_id == "acme"
      assert provider.site == SITE
      assert provider.route_address == "192.168.1.10"
      assert provider.kelso_domain == "home.example"
      assert provider.shared_policy is None
    case other:
      pytest.fail(repr(other))


def test_pangolin_config_passes_shared_policy(tmp_path):
  args = {**PANGOLIN_ARGS, "shared_policy": POLICY}
  provider = get_gateway_provider(_pangolin_ctx(tmp_path, args), "web")
  assert provider.shared_policy == POLICY


def test_pangolin_empty_shared_policy_is_unset():
  provider = _pangolin_provider(shared_policy="")
  assert provider.shared_policy is None


def test_pangolin_config_tags_can_carry_different_shared_policies(tmp_path):
  ctx = _pangolin_ctx(tmp_path, PANGOLIN_ARGS)
  ctx.config.gateway_providers["closed"] = GatewayProviderEntry(
    kind="pangolin",
    domain="home.example",
    args={**PANGOLIN_ARGS, "shared_policy": POLICY},
  )
  ctx.config.gateway_providers["open"] = GatewayProviderEntry(
    kind="pangolin",
    domain="open.example",
    args={**PANGOLIN_ARGS, "shared_policy": "open-policy-slug"},
  )

  closed = get_gateway_provider(ctx, "closed")
  opened = get_gateway_provider(ctx, "open")

  assert closed.shared_policy == POLICY
  assert opened.shared_policy == "open-policy-slug"


def _response(status: int, *, json_body=None, text: str = "", content_type: str = ""):
  resp = requests.Response()
  resp.status_code = status
  resp.headers["Content-Type"] = content_type
  resp._content = (json.dumps(json_body) if json_body is not None else text).encode()
  return resp


@pytest.mark.parametrize(
  "resp, call, present, absent",
  [
    (
      _response(
        404,
        text="<!DOCTYPE html><html lang='en-US'><head><title>404</title></head></html>",
        content_type="text/html; charset=utf-8",
      ),
      ("GET", "/org/acme/domains", "listOrgDomains"),
      ["not serving the integration API", "enable_integration_api"],
      ["DOCTYPE"],
    ),
    (
      _response(
        404,
        json_body={"message": "Organization not found", "success": False},
        content_type="application/json",
      ),
      ("GET", "/org/acme/domains", "listOrgDomains"),
      ["Organization not found"],
      ["not serving the integration API"],
    ),
    (
      _response(
        401, json_body={"message": "Unauthorized"}, content_type="application/json"
      ),
      ("GET", "/org/acme/domains", "listOrgDomains"),
      ["rejected the API key (401: Unauthorized)", "'acme'"],
      [],
    ),
    (
      _response(
        403,
        json_body={"message": "Key does not have permission perform this action"},
        content_type="application/json",
      ),
      ("PUT", "/org/acme/public-resource", "createResource"),
      ["'createResource' permission", "PUT /org/acme/public-resource"],
      # Pangolin checks org access before the per-action permission, so reaching
      # this 403 already proves the key is scoped to the org -- don't send the
      # operator off to re-check that.
      ["'acme'"],
    ),
  ],
  ids=[
    "html error names the wrong endpoint",
    "json error surfaces the api message",
    "rejected key with its reason",
    "403 names the missing permission",
  ],
)
def test_pangolin_failure_message(resp, call, present, absent):
  method, path, action = call
  message = _pangolin_provider()._failure(method, path, resp, action)

  for text in present:
    assert text in message
  for text in absent:
    assert text not in message


def test_pangolin_resolves_the_site_name_once():
  provider = _pangolin_provider(resolved=None)
  provider._request = Mock(return_value={"siteId": 7, "name": "kelso host"})

  assert provider._site_id() == 7
  provider._request.assert_called_once_with("GET", f"/org/acme/site/{SITE}", "getSite")

  assert provider._site_id() == 7
  assert provider._request.call_count == 1


def test_pangolin_refuses_an_unknown_site():
  provider = _pangolin_provider(site="no-such-site", resolved=None)
  provider._request = Mock(return_value={})

  with pytest.raises(GatewayProviderError, match="has no site 'no-such-site'"):
    provider._site_id()


def test_config_requires_route_address_for_proxying_providers(tmp_path):
  config = tmp_path / "config.toml"
  config.write_text(
    """
default_gateway_provider = "web"

[gateway_provider.web]
kind = "pangolin"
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


@pytest.mark.parametrize(
  "endpoint",
  [
    "http://pangolin.example:3003",
    "pangolin.example:3003",
    "ftp://pangolin.example",
  ],
)
def test_pangolin_refuses_a_non_https_endpoint(endpoint):
  with pytest.raises(GatewayProviderError, match="is not https"):
    _pangolin_provider(endpoint=endpoint)


def test_pangolin_https_endpoint_keeps_case_and_drops_trailing_slash():
  provider = _pangolin_provider(endpoint="HTTPS://Pangolin.Example:3003/")
  assert provider.endpoint == "HTTPS://Pangolin.Example:3003"


def test_pangolin_config_refuses_plaintext_endpoint(tmp_path):
  ctx = _pangolin_ctx(
    tmp_path, {**PANGOLIN_ARGS, "endpoint": "http://pangolin.example"}
  )
  with pytest.raises(GatewayProviderError, match="is not https"):
    get_gateway_provider(ctx, "web")


def test_pangolin_config_does_not_touch_the_network(tmp_path):
  provider = get_gateway_provider(_pangolin_ctx(tmp_path, PANGOLIN_ARGS), "web")
  assert provider._resolved_site_id is None


def test_pangolin_config_reports_missing_args(tmp_path):
  args = {k: v for k, v in PANGOLIN_ARGS.items() if k != "org_id"}
  with pytest.raises(GatewayProviderError, match="org_id"):
    get_gateway_provider(_pangolin_ctx(tmp_path, args), "web")


def test_pangolin_register_creates_resource_and_target():
  provider = _pangolin_provider()
  provider._find_resource = Mock(return_value=None)
  provider._domain_id = Mock(return_value="dom_1")
  provider._request = Mock(return_value={"resourceId": 12})

  provider.register_route(_route())

  create, target = provider._request.call_args_list
  assert create.args == ("PUT", "/org/acme/public-resource", "createResource")
  assert create.kwargs["json"] == {
    "name": "kelso:io.test.photos",
    "subdomain": "photos",
    "domainId": "dom_1",
    "mode": "http",
  }
  assert target.args == ("PUT", "/public-resource/12/target", "createTarget")
  assert target.kwargs["json"] == {
    "siteId": 3,
    "ip": "192.168.1.10",
    "port": 41000,
    "method": "http",
    "mode": "http",
    "enabled": True,
  }


def test_pangolin_register_reuses_resource_and_replaces_targets():
  provider = _pangolin_provider()
  provider._find_resource = Mock(return_value=_own_resource())
  provider._request = Mock()

  provider.register_route(_route(41001))

  delete, create = provider._request.call_args_list
  assert delete.args == ("DELETE", "/target/99", "deleteTarget")
  assert create.args == ("PUT", "/public-resource/12/target", "createTarget")
  assert create.kwargs["json"]["port"] == 41001


def test_pangolin_register_refuses_foreign_owner():
  provider = _pangolin_provider()
  provider._request = Mock()
  provider._find_resource = Mock(
    return_value={
      "resourceId": 12,
      "name": "my hand-made resource",
      "fullDomain": "photos.home.example",
    }
  )

  with pytest.raises(GatewayProviderError, match="already owned"):
    provider.register_route(_route())
  provider._request.assert_not_called()


def test_pangolin_register_forwards_https_scheme():
  provider = _pangolin_provider()
  provider._find_resource = Mock(return_value=None)
  provider._domain_id = Mock(return_value="dom_1")
  provider._request = Mock(return_value={"resourceId": 12})

  provider.register_route(_route(8443, "admin", scheme=Scheme.HTTPS))

  target = provider._request.call_args_list[-1]
  assert target.kwargs["json"]["method"] == "https"
  assert target.kwargs["json"]["port"] == 8443


def test_pangolin_unregister_deletes_resource():
  provider = _pangolin_provider()
  provider._request = Mock()
  provider._find_resource = Mock(return_value={"resourceId": 12})

  provider.unregister_route("photos", "home.example")

  provider._request.assert_called_once_with(
    "DELETE", "/public-resource/12", "deleteResource"
  )


def test_pangolin_route_owners_maps_name_prefix():
  provider = _pangolin_provider()
  provider._resources = Mock(
    return_value=[
      {
        "resourceId": 1,
        "name": "kelso:io.test.photos",
        "fullDomain": "photos.home.example",
        "targets": [{"ip": "10.0.0.5", "port": 41000}],
      },
      {
        "resourceId": 2,
        "name": "manual",
        "fullDomain": "manual.home.example",
        "targets": [{"ip": "10.0.0.5", "port": 80}],
      },
      {
        "resourceId": 3,
        "name": "nested",
        "fullDomain": "qbt.arr.home.example",
        "targets": [],
      },
      {
        "resourceId": 4,
        "name": "kelso:ignored",
        "fullDomain": "other.example.com",
        "targets": [],
      },
      {"resourceId": 5, "name": "bare", "fullDomain": "home.example", "targets": []},
      {"resourceId": 6, "name": "tcp", "fullDomain": None, "targets": []},
    ]
  )

  assert provider.route_owners() == {
    "photos": "io.test.photos",
    "manual": None,
  }
  _check_published_routes(provider)
  assert provider.list_routes() == [
    ("photos", "10.0.0.5:41000"),
    ("manual", "10.0.0.5:80"),
  ]


def test_pangolin_validate_reports_missing_domain_and_site():
  provider = _pangolin_provider()
  provider._domain = Mock(return_value=None)
  provider._request = Mock(side_effect=GatewayProviderError("404"))

  errors = provider.validate()

  assert any("has no domain 'home.example'" in e for e in errors)
  assert any(f"site {SITE!r} is not usable" in e for e in errors)


def test_pangolin_validate_passes_on_verified_domain():
  provider = _pangolin_provider()
  provider._domain = Mock(return_value={"domainId": "dom_1", "verified": True})
  provider._request = Mock(return_value={"siteId": 3})

  assert provider.validate() == []


def _policies(*nice_ids: str):
  return {
    "policies": [
      {"niceId": name, "resourcePolicyId": 40 + i} for i, name in enumerate(nice_ids)
    ]
  }


def _answer_policies(provider, policies: dict, other=None) -> None:
  provider._request = Mock(
    side_effect=lambda method, path, action, **kwargs: (
      policies if action == "listResourcePolicies" else other
    )
  )


def _attach_call(provider):
  return next(
    c for c in provider._request.call_args_list if c.args[2] == "updateResource"
  )


def test_pangolin_register_attaches_shared_policy_on_create():
  provider = _pangolin_provider(shared_policy=POLICY)
  provider._find_resource = Mock(return_value=None)
  provider._domain_id = Mock(return_value="dom_1")
  _answer_policies(provider, _policies(POLICY), {"resourceId": 12})

  provider.register_route(_route())

  attach = _attach_call(provider)
  assert attach.args == ("POST", "/public-resource/12", "updateResource")
  assert attach.kwargs["json"] == {"resourcePolicyId": 40}


# Pangolin's list-resources endpoint does not return resourcePolicyId, so a
# resource that already carries the policy is indistinguishable from one
# that does not. Re-attaching is the idempotent way out; don't skip on a
# field the real API never sends.
@pytest.mark.parametrize(
  "resource",
  [_own_resource(), _own_resource(resourcePolicyId=40)],
  ids=["on reuse", "again when the resource says it has it"],
)
def test_pangolin_register_attaches_shared_policy_to_its_resource(resource):
  provider = _pangolin_provider(shared_policy=POLICY)
  provider._find_resource = Mock(return_value=resource)
  _answer_policies(provider, _policies(POLICY))

  provider.register_route(_route(41001))

  assert _attach_call(provider).kwargs["json"] == {"resourcePolicyId": 40}


def test_pangolin_register_refuses_unknown_shared_policy():
  provider = _pangolin_provider(shared_policy=POLICY)
  provider._find_resource = Mock()
  provider._request = Mock(return_value={"policies": []})

  with pytest.raises(
    GatewayProviderError, match="has no shared policy 'closed-spea-hammondii'"
  ):
    provider.register_route(_route())
  provider._find_resource.assert_not_called()


def test_pangolin_validate_reports_missing_shared_policy():
  provider = _pangolin_provider(shared_policy=POLICY)
  provider._domain = Mock(return_value={"domainId": "dom_1", "verified": True})
  _answer_policies(provider, {"policies": []}, {"siteId": 3})

  errors = provider.validate()

  assert any("has no shared policy 'closed-spea-hammondii'" in e for e in errors)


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
      gateway_providers={"web": {"kind": "noop", "domain": "home.example"}},
    ),
    kelso_db=lambda: None,
    app_store=lambda _app: store,
  )
  with patch("kelso.operations.routes.get_gateway_provider", return_value=provider):
    preflight_app_routes(_run_data(spec), ctx)


def test_register_with_no_route_metadata():
  run_data = _run_data(_web_spec("net.klso.photos", "photos"))
  ctx = Mock()
  with (
    patch("kelso.operations.routes.get_gateway_provider") as provider,
    patch("kelso.operations.routes.route_ip", return_value="127.0.0.1"),
  ):
    register_app_routes(run_data, ctx)
  spec = provider.return_value.register_route.call_args.args[0]
  assert spec.desc == "" and spec.sign_in is None
  assert spec.admin is None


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

  match get_gateway_provider(ctx, "cf"):
    case CloudflareTunnelGatewayProvider() as provider:
      assert provider.tunnel_id == TUNNEL
      assert provider.route_address == "192.168.1.10"
      assert provider.kelso_domain == "home.example"
    case other:
      pytest.fail(repr(other))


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


def test_cloudflare_register_refuses_a_hostname_it_does_not_own():
  api = _FakeCloudflare(records=[_record("kelso:io.test.other")])
  provider = _cf_provider(api)

  with pytest.raises(
    GatewayProviderError, match="already owned by app 'io.test.other'"
  ):
    provider.register_route(_route())

  assert api.ingress == [{"service": "http_status:404"}]


def test_cloudflare_register_refuses_a_record_with_no_kelso_comment():
  api = _FakeCloudflare(records=[_record("")])
  provider = _cf_provider(api)

  with pytest.raises(GatewayProviderError, match="non-Kelso proxy host"):
    provider.register_route(_route())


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
