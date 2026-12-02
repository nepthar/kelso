from pathlib import Path

import pytest
from pydantic import ValidationError

from kelso.lib.apps import AppID
from kelso.lib.crypto import FernetCryptoEngine, NoopCryptoEngine
from kelso.lib.manifest import ConfigEntry, parse_manifest
from kelso.lib.secrets import generate_secret
from kelso.lib.spec import KELSO_CONFIG_ENV_PREFIX, AppConfig, AppSpec
from kelso.lib.store import AppStore

FIXTURES = Path(__file__).parent / "fixtures" / "apps"


# ── ConfigEntry schema ────────────────────────────────────────────────────
def test_empty_config_entry_uses_all_defaults():
  entry = ConfigEntry.model_validate({})
  assert entry.desc == ""
  assert entry.default is None
  assert entry.secret is False


def test_secret_with_default():
  entry = ConfigEntry.model_validate({"secret": True, "default": "auto"})
  assert entry.secret is True
  assert entry.default == "auto"


def test_plain_with_default_and_desc():
  entry = ConfigEntry.model_validate({"default": "photos", "desc": "the subdomain"})
  assert entry.secret is False
  assert entry.default == "photos"
  assert entry.desc == "the subdomain"


def test_unknown_key_rejected():
  with pytest.raises(ValidationError):
    ConfigEntry.model_validate({"bogus": 1})


def test_legacy_kind_key_rejected():
  # A `kind` key is refused.
  with pytest.raises(ValidationError):
    ConfigEntry.model_validate({"kind": "str"})


# ── Manifest parsing + spec resolution ───────────────────────────────────
MANIFEST = b"""
[app]
version = "0.1.0"
network_mode = "open"

[config]
admin_pass = { secret = true, default = "auto" }
admin_user = {}
subdomain  = { default = "photos" }

[run.main]
image = "alpine:latest"
env   = { ADMIN_USER = "${admin_user}" }
"""


def _spec_from(manifest_bytes):
  return AppSpec.from_bytes(
    manifest_bytes, AppID("io.test.example"), Path("manifest.toml")
  )


def test_app_spec_resolves_config():
  spec = _spec_from(MANIFEST)

  secret = spec.config["admin_pass"]
  required = spec.config["admin_user"]
  plain = spec.config["subdomain"]

  assert isinstance(secret, AppConfig)
  assert secret.secret is True and secret.default == "auto"
  # secret-with-default has no usable default (generated at load time)
  assert secret.has_default() is False

  assert required.secret is False and required.default is None
  assert required.has_default() is False

  assert plain.secret is False and plain.default == "photos"
  assert plain.has_default() is True

  # env var substitution wiring uses the config prefix
  assert plain.env_name() == f"{KELSO_CONFIG_ENV_PREFIX}_subdomain"


def test_config_env_var_is_not_rewritten_on_the_spec():
  spec = _spec_from(MANIFEST)
  env = spec.run_units["main"].environment
  assert env["ADMIN_USER"] == "${admin_user}"
  assert spec.config["admin_user"].env_name() == (
    f"{KELSO_CONFIG_ENV_PREFIX}_admin_user"
  )


def test_fixtures_parse_with_config_section():
  for bundle in ("net.klso.basic-features.klso", "routes-demo.klso"):
    path = FIXTURES / bundle / "manifest.toml"
    manifest = parse_manifest(path.read_bytes(), AppID(bundle.split(".klso")[0]), path)
    assert manifest.config  # non-empty [config] section


# ── config.logtab round-trip (secret bool persistence) ────────────────────
def test_store_secret_round_trip_encrypts(tmp_path):
  path = tmp_path / "config.logtab"
  store = AppStore.from_path(path, FernetCryptoEngine("master-key"))
  store.set_config("admin_pass", secret=True, value="hunter2")

  secret, value = store.get_config("admin_pass")
  assert secret is True
  assert value == "hunter2"

  # At rest it is stored as {"secret": true, "value": <ciphertext>}, and the
  # plaintext appears nowhere in the file.
  assert "hunter2" not in path.read_text()


def test_store_plain_round_trip_is_plaintext(tmp_path):
  store = AppStore.from_path(tmp_path / "config.logtab", NoopCryptoEngine())
  store.set_config("admin_user", secret=False, value="alice")

  secret, value = store.get_config("admin_user")
  assert secret is False
  assert value == "alice"

  assert store.has_config("admin_user")
  assert not store.has_config("missing")
  assert store.get_config("missing") == (None, None)


def test_store_keeps_binds_and_meta(tmp_path):
  store = AppStore.from_path(tmp_path / "config.logtab", NoopCryptoEngine())
  store.set_bind("media", "nas_media")
  store.set_meta("origin", "/kelso/apps/io.test.example.klso")

  assert store.list_binds() == {"media": "nas_media"}
  assert store.get_meta("origin") == "/kelso/apps/io.test.example.klso"
  assert store.get_meta("loaded_at") is None


@pytest.mark.parametrize(
  ("pattern", "length"),
  [("{hex:4}", 4), ("{hex}", 16), ("{alnum:6}", 6), ("id-{hex:2}", 5)],
)
def test_generated_secrets_count_characters(pattern, length):
  assert len(generate_secret(pattern)) == length


def test_a_manifest_must_say_its_network_mode(tmp_path):
  source = tmp_path / "manifest.toml"
  text = b'[app]\nversion = "1"\n[run.main]\nimage = "alpine"\n'
  with pytest.raises(ValueError) as refused:
    parse_manifest(text, AppID("demo"), source)
  assert 'app.network_mode: required. Add network_mode = "open" under [app]' in str(
    refused.value
  )
  assert "got:" not in str(refused.value)
