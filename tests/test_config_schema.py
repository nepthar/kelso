from pathlib import Path

import pytest
from pydantic import ValidationError

from kelso.lib.app_config import ConfigSource
from kelso.lib.apps import AppID
from kelso.lib.crypto import FernetCryptoEngine, NoopCryptoEngine
from kelso.lib.manifest import ConfigEntry, parse_manifest
from kelso.lib.secrets import generate_secret
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStore, StoredConfig

FIXTURES = Path(__file__).parent / "fixtures" / "apps"


# ── ConfigEntry schema ────────────────────────────────────────────────────
def test_unknown_key_rejected():
  with pytest.raises(ValidationError):
    ConfigEntry.model_validate({"bogus": 1})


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


# ── config.logtab round-trip (secret bool persistence) ────────────────────
def test_store_secret_round_trip_encrypts(tmp_path):
  path = tmp_path / "config.logtab"
  store = AppStore.from_path(path, FernetCryptoEngine("master-key"))
  store.set_config("admin_pass", secret=True, value="hunter2")

  assert store.stored_config("admin_pass") == StoredConfig(
    True, "hunter2", ConfigSource.SET
  )

  # At rest it is stored as {"secret": true, "value": <ciphertext>}, and the
  # plaintext appears nowhere in the file.
  assert "hunter2" not in path.read_text()


def test_store_plain_round_trip_is_plaintext(tmp_path):
  store = AppStore.from_path(tmp_path / "config.logtab", NoopCryptoEngine())
  store.set_config("admin_user", secret=False, value="alice")

  assert store.stored_config("admin_user") == StoredConfig(
    False, "alice", ConfigSource.SET
  )
  assert store.has_config("admin_user")
  assert not store.has_config("missing")
  assert store.stored_config("missing") is None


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
  assert 'app.network_mode: required. One of "open", "restrict"' in str(refused.value)
  assert "got:" not in str(refused.value)
