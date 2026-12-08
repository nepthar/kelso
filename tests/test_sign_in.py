import pytest

from kelso.lib.access import access_card
from kelso.lib.manifest import ConfigError
from tests.conftest import spec_of

APP = "net.test.recipes"

BASE = """\
[app]
version = "1.0"
network_mode = "open"

[config]
proxy_secret = { secret = true, default = "auto" }
gateway_key = { secret = true, default = "" }

[run.main]
image = "alpine:latest"
routes = { main = { port = "9000" } }
"""

HEADER = (
  BASE
  + """
[sign_in]
level = "header"
user_header = "X-Forwarded-User"
headers = { X-Proxy-Secret = "${proxy_secret}" }
entry_path = "/login?redirect=${return_path}"
"""
)


def test_a_header_level_manifest_parses(tmp_path):
  spec = spec_of(tmp_path, HEADER)

  assert spec.sign_in.level == "header"
  assert spec.sign_in.config_refs == ("proxy_secret",)
  assert ("info", "Sign-in") in [(i.level, i.category) for i in access_card(spec)]


def test_a_manifest_without_sign_in_has_none(tmp_path):
  assert spec_of(tmp_path, BASE).sign_in is None


@pytest.mark.parametrize(
  "sign_in, error",
  [
    ('level = "header"', "level 'header' needs user_header"),
    (
      'level = "header"\nuser_header = "X-User"\nhandoff_page = "h.html"',
      "handoff_page does not belong to level 'header'",
    ),
    ('level = "session"', "level 'session' needs start_session"),
    (
      'level = "session"\nuser_header = "X-User"\n'
      '[sign_in.commands.start_session]\ncmd = "true"',
      "user_header does not belong to level 'session'",
    ),
    (
      'level = "handoff"\nhandoff_page = "h.html"\n'
      '[sign_in.commands.start_session]\ncmd = "true"',
      "level 'handoff' needs end_session",
    ),
    (
      'level = "header"\nuser_header = "X-User"\nheaders = { X-S = "${nope}" }',
      "references ${nope}",
    ),
    (
      'level = "header"\nuser_header = "X-User"\naccounts = ["admin"]\n'
      '[sign_in.commands.list_accounts]\ncmd = "true"',
      "keep one",
    ),
    (
      'level = "header"\nuser_header = "X-User"\n'
      '[sign_in.commands.list_accounts]\ncmd = "true"\nrun_unit = "other"',
      "run_unit 'other' is not declared",
    ),
    ('level = "credential"', "sign_in.level"),
    (
      'level = "header"\nuser_header = "X-User"\nentry_path = "login"',
      "entry_path must start with /",
    ),
    (
      'level = "header"\nuser_header = "X-User"\n'
      'entry_path = "/login?next=${proxy_secret}"',
      "it can only use ${return_path}",
    ),
    ('level = "header"\nuser_header = "X User"', "sign_in.user_header"),
  ],
)
def test_a_sign_in_section_that_does_not_fit_its_level_is_refused(
  tmp_path, sign_in, error
):
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}\n[sign_in]\n{sign_in}\n")
  assert error in str(raised.value)


def _load(kelso_env, manifest: str) -> None:
  bundle = kelso_env.local_repo / f"{APP}.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(manifest)
  result = kelso_env.run("load", APP)
  assert result.returncode == 0, result.stderr


def test_sign_in_test_prints_headers_without_secret_values(kelso_env):
  _load(kelso_env, HEADER)

  result = kelso_env.run("sign-in", "test", APP, "family")

  assert result.returncode == 0, result.stderr
  assert result.stdout.splitlines() == [
    "X-Forwarded-User: family",
    "X-Proxy-Secret: <secret>",
  ]


def test_sign_in_test_refuses_an_account_the_manifest_does_not_list(kelso_env):
  _load(kelso_env, HEADER + 'accounts = ["admin"]\n')

  result = kelso_env.run("sign-in", "test", APP, "family")

  assert result.returncode != 0
  assert "no app account 'family'" in result.stderr


def test_an_empty_default_secret_stays_unset_and_does_not_block(kelso_env):
  _load(
    kelso_env,
    HEADER.replace("${proxy_secret}", "${gateway_key}"),
  )

  assert kelso_env.run("start", APP).returncode == 0
  result = kelso_env.run("sign-in", "test", APP, "family")
  assert result.returncode != 0
  assert f"kelso config {APP} gateway_key=-" in result.stderr


def test_sign_in_test_refuses_an_app_without_sign_in(kelso_env):
  _load(kelso_env, BASE)

  result = kelso_env.run("sign-in", "test", APP, "family")

  assert result.returncode != 0
  assert "no [sign_in] section" in result.stderr
