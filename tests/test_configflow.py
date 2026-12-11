import pytest

from kelso.cli.configform import run_form
from kelso.lib.config import load_config_file
from kelso.lib.configflow import (
  EMPTY_CONFIG_RESPONSE,
  ConfigField,
  ConfigRequest,
  ConfigResponse,
)
from kelso.lib.configflow.gateway_provider import (
  apply_gateway_provider_config,
  gateway_provider_config_request,
  resolve_gateway_provider,
  secret_ref,
)
from kelso.lib.gateways import PROVIDERS, CloudflareTunnelGatewayProvider
from kelso.lib.kelso import KelsoCtx


def _answers(monkeypatch, *script: str) -> None:
  queue = list(script)

  def scripted(prompt: str = "") -> str:
    if not queue:
      raise EOFError
    return queue.pop(0)

  monkeypatch.setattr("builtins.input", scripted)


def _request(**overrides) -> ConfigRequest:
  fields = overrides.pop(
    "fields",
    (
      ConfigField(name="admin_email", desc="Login for the web interface"),
      ConfigField(name="timezone", default="UTC", desc="IANA timezone"),
      ConfigField(name="api_key", secret=True),
      ConfigField(name="pool_size", default="5", section="advanced"),
    ),
  )
  return ConfigRequest(title="demo", fields=fields, **overrides)


# ── the model ──────────────────────────────────────────────────────────────
def test_display_says_what_is_on_file():
  assert ConfigField(name="a", value="set-value").display() == "set-value"
  assert ConfigField(name="a", default="UTC").display() == "UTC (default)"
  assert ConfigField(name="a").display() == "(required)"
  assert ConfigField(name="a", required=False).display() == "(unset)"
  assert ConfigField(name="a", secret=True).display() == "(not set)"
  assert ConfigField(name="a", secret=True, secret_set=True).display() == "(set)"
  made_at_load = ConfigField(name="a", secret=True, required=False, source="missing")
  assert made_at_load.display() == "(generated at load)"


def test_missing_lists_required_fields_with_nothing_to_fall_back_on():
  assert _request().missing() == ["admin_email", "api_key"]


def test_a_set_secret_is_not_missing():
  request = _request(
    fields=(ConfigField(name="api_key", secret=True, secret_set=True),)
  )
  assert request.missing() == []


def test_validate_refuses_unknown_names_and_empty_values():
  request = _request()
  errors = request.validate({"nope": "x", "timezone": ""})

  assert "no config named 'nope'" in errors[0]
  assert "timezone cannot be empty" in errors[1]


def test_a_partial_answer_is_valid():
  assert _request().validate({"admin_email": "a@b.c"}) == []


def test_response_refuses_values_it_cannot_apply():
  request = _request()
  response = request.response({"admin_email": "a@b.c", "api_key": "k"})

  assert response == ConfigResponse(values={"admin_email": "a@b.c", "api_key": "k"})
  with pytest.raises(ValueError, match="no config named 'nope'"):
    request.response({"nope": "x"})


# ── the terminal form ──────────────────────────────────────────────────────
# The wizard asks each basic field in order (admin_email, timezone, api_key),
# then offers the advanced ones, then loops on the review screen.
def test_wizard_walks_the_fields_then_submits(monkeypatch):
  _answers(monkeypatch, "a@b.c", "", "secret-value", "n", "s")

  response = run_form(_request())

  assert response.values == {"admin_email": "a@b.c", "api_key": "secret-value"}


def test_enter_keeps_what_is_already_there(monkeypatch):
  _answers(monkeypatch, "", "", "", "n", "s")

  assert run_form(_request()) == EMPTY_CONFIG_RESPONSE


def test_advanced_fields_are_offered_but_skipped_by_default(monkeypatch):
  # Declining the offer means the extra "20" is never consumed as an answer.
  _answers(monkeypatch, "a@b.c", "", "k", "n", "20", "s")
  response = run_form(_request())
  assert "pool_size" not in response.values

  _answers(monkeypatch, "a@b.c", "", "k", "y", "20", "s")
  response = run_form(_request())
  assert response.values["pool_size"] == "20"


def test_a_missing_required_field_is_asked_even_when_advanced(monkeypatch):
  request = _request(
    fields=(ConfigField(name="token", secret=True, section="advanced"),)
  )
  _answers(monkeypatch, "t", "s")

  response = run_form(request)

  assert response.values == {"token": "t"}


def test_review_can_send_you_back_to_one_field(monkeypatch):
  _answers(monkeypatch, "a@b.c", "", "k", "n", "timezone", "America/Denver", "s")

  response = run_form(_request())

  assert response.values["timezone"] == "America/Denver"
  assert response.values["admin_email"] == "a@b.c"


def test_a_partial_answer_can_be_submitted(monkeypatch):
  _answers(monkeypatch, "a@b.c", "", "", "n", "s")

  response = run_form(_request())

  assert response.values == {"admin_email": "a@b.c"}


def test_the_form_never_echoes_a_secret(monkeypatch, capsys):
  _answers(monkeypatch, "a@b.c", "", "hunter2", "n", "s")

  run_form(_request())

  assert "hunter2" not in capsys.readouterr().out


def test_form_cancels_on_quit_and_on_eof(monkeypatch):
  _answers(monkeypatch, "a@b.c", "", "k", "n", "q")
  assert run_form(_request()) == EMPTY_CONFIG_RESPONSE
  assert run_form(_request()) == EMPTY_CONFIG_RESPONSE


def test_an_unknown_choice_at_review_says_so_and_keeps_going(monkeypatch, capsys):
  _answers(monkeypatch, "a@b.c", "", "k", "n", "nope", "s")

  response = run_form(_request())

  assert "No field 'nope'" in capsys.readouterr().out
  assert response.values == {"admin_email": "a@b.c", "api_key": "k"}


# ── gateway providers ────────────────────────────────────────────────────────
CF = CloudflareTunnelGatewayProvider

CF_ANSWERS = {
  "domain": "example.com",
  "route_address": "10.0.0.5",
  "account_id": "acct-1",
  "tunnel_id": "tun-1",
  "api_token": "cf-token",
}


def ctx_for(kelso_env) -> KelsoCtx:
  return KelsoCtx(load_config_file(kelso_env.config))


def _configure_cf(kelso_env, values: dict[str, str]) -> list[str]:
  ctx = ctx_for(kelso_env)
  request = gateway_provider_config_request("cf", CF, ctx)
  return apply_gateway_provider_config("cf", CF, request.response(values), ctx)


def test_provider_fields_cover_required_args():
  for kind, provider in PROVIDERS.items():
    offered = {
      f"{f.name}_secret" if f.secret else f.name
      for f in provider.config_fields()
      if f.required
    }
    assert set(provider.REQUIRED_ARGS) <= offered, kind


def test_resolving_a_new_tag_needs_a_kind_and_refuses_an_unknown_one(kelso_env):
  ctx = ctx_for(kelso_env)

  assert resolve_gateway_provider("cf", ctx, "cloudflare_tunnel") is CF
  with pytest.raises(ValueError, match="needs a kind"):
    resolve_gateway_provider("cf", ctx)
  with pytest.raises(ValueError, match="Unknown gateway provider kind 'nope'"):
    resolve_gateway_provider("cf", ctx, "nope")


def test_resolving_an_existing_tag_reads_its_kind_and_refuses_a_different_one(
  kelso_env,
):
  _configure_cf(kelso_env, CF_ANSWERS)
  ctx = ctx_for(kelso_env)

  assert resolve_gateway_provider("cf", ctx) is CF
  with pytest.raises(ValueError, match="already 'cloudflare_tunnel'"):
    resolve_gateway_provider("cf", ctx, "pangolin")


def test_provider_request_asks_for_the_secret_not_its_reference(kelso_env):
  request = gateway_provider_config_request("cf", CF, ctx_for(kelso_env))

  names = [f.name for f in request.fields]
  assert names[:2] == ["domain", "route_address"]
  assert "api_token" in names
  assert "api_token_secret" not in names


def test_applying_a_provider_response_writes_the_block_and_stores_the_secret(
  kelso_env,
):
  assert "api_token" in _configure_cf(kelso_env, CF_ANSWERS)

  ctx = ctx_for(kelso_env)
  written = ctx.config.gateway_providers["cf"]
  assert written.kind == "cloudflare_tunnel"
  assert written.domain == "example.com"
  assert written.args["account_id"] == "acct-1"
  assert written.args["api_token_secret"] == secret_ref("cf", "api_token")
  # The token itself never lands in config.toml.
  assert "cf-token" not in ctx.config.config_path.read_text()
  assert ctx.kelso_db.get_secret(secret_ref("cf", "api_token")) == "cf-token"


def test_a_second_pass_keeps_answers_it_was_not_given_again(kelso_env):
  _configure_cf(kelso_env, CF_ANSWERS)

  request = gateway_provider_config_request("cf", CF, ctx_for(kelso_env))
  assert request.field("account_id").value == "acct-1"
  assert request.field("api_token").secret_set is True
  assert request.missing() == []

  _configure_cf(kelso_env, {"tunnel_id": "tun-2"})

  written = ctx_for(kelso_env).config.gateway_providers["cf"]
  assert written.args["tunnel_id"] == "tun-2"
  assert written.args["account_id"] == "acct-1"
  assert written.domain == "example.com"


# ── apps: binds and routes ─────────────────────────────────────────────────
def _app_request(kelso_env, app: str) -> tuple:
  from kelso.lib.configflow.app import app_config_request

  ctx = ctx_for(kelso_env)
  spec = ctx.bundle_spec(ctx.resolve_app_id(app))
  return spec, ctx, app_config_request(spec, ctx)


def test_choices_are_validated():
  request = ConfigRequest(
    title="demo",
    fields=(
      ConfigField(name="pick", choices=("a", "b")),
      ConfigField(name="empty", choices=()),
    ),
  )

  assert request.validate({"pick": "a"}) == []
  assert request.validate({"pick": "c"}) == ["demo: pick must be one of: a, b"]
  assert request.validate({"empty": "x"}) == [
    "demo: empty must be one of: (none defined)"
  ]


def test_a_host_volume_is_a_choice_of_the_declared_host_volumes(kelso_env):
  _, _, request = _app_request(kelso_env, "host-volumes")

  bind = request.field("volume.hostvol1")
  assert bind.choices == ("media", "other")
  assert bind.desc == "Where your extra stuff lives"
  assert "volume.hostvol1" in request.missing()


def test_every_route_is_a_choice_of_providers_admin_ones_included(kelso_env):
  _, _, request = _app_request(kelso_env, "routes-demo")

  routes = {f.name: f for f in request.fields if f.name.startswith("route.")}
  assert set(routes) == {"route.main", "route.api", "route.admin"}
  # Pick several, or none: `none` is what picking nothing sends, not a choice.
  assert routes["route.admin"].choices == ("web",)
  assert routes["route.admin"].multi
  assert routes["route.admin"].empty_value == "none"
  # The first provider picked is the primary: its URL is what the app is given.
  assert routes["route.admin"].primary_desc == (
    "Primary route: passed to the app as ${routes.admin}"
  )
  assert routes["route.main"].primary_desc == (
    "Primary route: passed to the app as ${routes.main} and ${klso.domain}"
  )
  assert all(not field.required for field in routes.values())
  # Where each provider would publish it, so a front end can offer the primary by URL.
  (admin_url,) = routes["route.admin"].choice_urls
  (main_url,) = routes["route.main"].choice_urls
  assert admin_url.startswith("https://admin-photos.")
  assert main_url.startswith("https://photos.")
  assert not request.validate({"route.admin": "none"})
  assert request.validate({"route.admin": "web,none"})


def test_picking_no_provider_in_the_form_publishes_a_route_nowhere(kelso_env):
  from kelso.lib.configflow.app import apply_app_config

  spec, ctx, _ = _app_request(kelso_env, "routes-demo")
  apply_app_config(spec, ConfigResponse(values={"route.main": "web"}), ctx)
  apply_app_config(spec, ConfigResponse(values={"route.main": "none"}), ctx)
  assert ctx.app_store(spec.app).get_route_assignment("main") == []


def test_applying_binds_and_routes_goes_through_bind_and_assign_route(kelso_env):
  from kelso.lib.configflow.app import apply_app_config

  (kelso_env.root / "external-data").mkdir()
  spec, ctx, _ = _app_request(kelso_env, "host-volumes")
  written = apply_app_config(
    spec, ConfigResponse(values={"volume.hostvol1": "media"}), ctx
  )
  assert written == ["volume.hostvol1"]
  assert ctx.app_store(spec.app).list_binds() == {"hostvol1": "media"}

  spec, ctx, _ = _app_request(kelso_env, "routes-demo")
  apply_app_config(spec, ConfigResponse(values={"route.admin": "web"}), ctx)
  assert ctx.app_store(spec.app).get_route_assignment("admin") == ["web"]


def test_a_bind_to_an_undeclared_host_volume_is_refused(kelso_env):
  from kelso.lib.configflow.app import apply_app_config

  spec, ctx, _ = _app_request(kelso_env, "host-volumes")
  with pytest.raises(ValueError, match="must be one of: media, other"):
    apply_app_config(spec, ConfigResponse(values={"volume.hostvol1": "nope"}), ctx)


def test_the_line_form_lists_a_fields_choices(monkeypatch, capsys):
  request = ConfigRequest(
    title="demo",
    fields=(ConfigField(name="volume.files", choices=("media", "other")),),
  )
  _answers(monkeypatch, "media", "s")

  response = run_form(request)

  assert "  one of: media, other\n" in capsys.readouterr().out
  assert response.values == {"volume.files": "media"}


def test_run_group_is_a_choice_and_its_default_stays_unset(kelso_env):
  from kelso.lib.configflow.app import app_config_request, apply_app_config
  from tests.test_api import ctx

  assert kelso_env.run("load", "ports-demo").returncode == 0
  c = ctx()
  spec = c.require_loaded_spec(c.resolve_app_id("ports-demo"))
  field = app_config_request(spec, c).field("run_group")
  assert field.choices == (
    "always",
    "service",
    "network",
    "early_app",
    "app",
    "late_app",
  )
  assert apply_app_config(spec, ConfigResponse(values={"run_group": "app"}), c) == []
  written = apply_app_config(spec, ConfigResponse(values={"run_group": "network"}), c)
  assert written == ["run_group"]


def test_a_stored_secret_is_not_shown_when_the_manifest_stops_calling_it_one(
  tmp_path, kelso_env
):
  from kelso.lib.configflow.app import config_fields
  from tests.conftest import spec_of
  from tests.test_api import ctx

  spec = spec_of(
    tmp_path,
    '[app]\nversion = "1"\nnetwork_mode = "open"\n'
    '[config]\ntoken = { desc = "no longer a secret" }\n'
    '[run.main]\nimage = "alpine"\n',
  )
  store = ctx().app_store("demo")
  store.set_config("token", True, "hunter2")

  (field,) = [f for f in config_fields(spec, store) if f.name == "token"]

  assert field.value is None
  assert not field.is_set
