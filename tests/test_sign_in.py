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

COMMAND = """
[commands.sign-in]
cmd = "python /app/sign_in.py"
"""

SESSION = (
  BASE
  + COMMAND
  + """
[sign_in]
level = "session"
command = "sign-in"
accounts = ["alice"]
"""
)

ANSWERS = """
[run.answers]
image = "python:3.13-alpine"
ports = { sign-in = { port = "9100", type = "sign_in" } }
"""

SERVICE = (
  BASE
  + ANSWERS
  + """
[sign_in]
level = "session"
service = "answers"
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
    ('level = "header"', 'level "header" needs user_header'),
    (
      'level = "header"\nuser_header = "X-User"\nhandoff_page = "h.html"',
      "sign_in.handoff_page",
    ),
    ('level = "header"\nuser_header = "X-User"\ncommand = "s"', "command is only"),
    ('level = "session"', 'level "session" needs command'),
    ('level = "session"\ncommand = "nope"', "'nope' is not declared in [commands]"),
    (
      'level = "session"\ncommand = "sign-in"\nuser_header = "X-User"',
      'user_header is only for level "header"',
    ),
    (
      'level = "session"\ncommand = "sign-in"\nentry_path = "/web/"',
      'entry_path is only for level "header"',
    ),
    ('level = "handoff"', "sign_in.level"),
    (
      'level = "header"\nuser_header = "X-User"\nheaders = { X-S = "${nope}" }',
      "references ${nope}",
    ),
    ('level = "credential"', "sign_in.level"),
    (
      'level = "header"\nuser_header = "X-User"\nentry_path = "login"',
      "entry_path must be a path starting with a single /",
    ),
    (
      'level = "header"\nuser_header = "X-User"\nentry_path = "//evil.com"',
      "entry_path must be a path starting with a single /",
    ),
    (
      'level = "header"\nuser_header = "X-User"\n'
      'entry_path = "/login?next=${proxy_secret}"',
      "it can only use ${return_path}",
    ),
    ('level = "header"\nuser_header = "X User"', "sign_in.user_header"),
    ('level = "session"\ncommand = "sign-in"\nopen_paths = ["/"]', "whole app"),
    ('level = "session"\ncommand = "sign-in"\nopen_paths = [""]', "whole app"),
    (
      'level = "session"\ncommand = "sign-in"\nservice = "answers"',
      "command or service, not both",
    ),
    ('level = "session"\nservice = "nope"', "'nope' is not a [run] unit with a port"),
    (
      'level = "header"\nuser_header = "X-User"\nservice = "answers"',
      'service is only for level "session"',
    ),
    ('open_paths = ["/api/"]', "belongs to the unit [sign_in] service names"),
    ('level = "session"\nservice = "main"', "belongs to the unit [sign_in] service"),
    (
      'level = "session"\nservice = "answers"\n[adv_config]\n'
      'sign_in_secret = { secret = true, default = "x" }',
      "sign_in_secret is the name kelso gives",
    ),
    (
      'level = "session"\nservice = "answers"\n[run.answers.routes]\n'
      'web = { port = "9100" }',
      "container port 9100 is also [run.answers.routes.web]",
    ),
    (
      'level = "session"\nservice = "answers"\n[run.answers.env]\n'
      'KLSO_SIGN_IN_SECRET = "mine"',
      "KLSO_SIGN_IN_SECRET is set by kelso",
    ),
  ],
)
def test_a_sign_in_section_that_does_not_fit_its_level_is_refused(
  tmp_path, sign_in, error
):
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}{COMMAND}{ANSWERS}\n[sign_in]\n{sign_in}\n")
  assert error in str(raised.value)


@pytest.mark.parametrize(
  "path",
  [
    "api",
    "//api",
    "/api//x",
    "/api/../admin",
    "/./api",
    "/api/..",
    "/api%2F",
    "/api?x=1",
    "/api#x",
    "/api/*",
    "/api;x",
    "/api\\x",
    "/my api",
  ],
)
def test_an_open_path_that_is_not_a_plain_prefix_is_refused(tmp_path, path):
  sign_in = f'level = "session"\ncommand = "sign-in"\nopen_paths = [{path!r}]'
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}{COMMAND}\n[sign_in]\n{sign_in}\n")
  assert "must be a path prefix" in str(raised.value)


def test_open_paths_are_on_the_access_card(tmp_path):
  spec = spec_of(tmp_path, SESSION + 'open_paths = ["/api/", "/.well-known"]\n')

  assert spec.sign_in.open_paths == ["/api/", "/.well-known"]
  card = [(i.level, i.summary) for i in access_card(spec) if i.category == "Sign-in"]
  assert ("caution", "open without gateway sign-in: /api/, /.well-known") in card


def test_open_paths_alone_need_no_level(tmp_path):
  spec = spec_of(tmp_path, BASE + '\n[sign_in]\nopen_paths = ["/api/"]\n')

  assert spec.sign_in.level is None
  card = [(i.level, i.summary) for i in access_card(spec) if i.category == "Sign-in"]
  assert card == [("caution", "open without gateway sign-in: /api/")]


@pytest.mark.parametrize(
  "sign_in, error",
  [
    ("", "needs a level, or open_paths alone"),
    ("open_paths = []", "needs a level, or open_paths alone"),
    ('open_paths = ["/api/"]\nuser_header = "X-User"', "user_header needs a level"),
    ('open_paths = ["/api/"]\ncommand = "sign-in"', "command needs a level"),
    ('open_paths = ["/api/"]\naccounts = ["a"]', "accounts needs a level"),
    ('open_paths = ["/api/"]\nservice = "main"', "service needs a level"),
  ],
)
def test_a_sign_in_section_without_a_level_holds_only_open_paths(
  tmp_path, sign_in, error
):
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}{COMMAND}\n[sign_in]\n{sign_in}\n")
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

  status = kelso_env.run("status", APP, "--all")
  assert status.returncode == 0
  assert "gateway_key: (not set)" in status.stdout

  assert kelso_env.run("start", APP).returncode == 0
  result = kelso_env.run("sign-in", "test", APP, "family")
  assert result.returncode != 0
  assert f"kelso config {APP} gateway_key=-" in result.stderr


def test_sign_in_test_refuses_an_app_without_sign_in(kelso_env):
  _load(kelso_env, BASE)

  result = kelso_env.run("sign-in", "test", APP, "family")

  assert result.returncode != 0
  assert "no [sign_in] section" in result.stderr


def test_a_session_level_manifest_parses(tmp_path):
  spec = spec_of(tmp_path, SESSION)

  assert spec.sign_in.command == "sign-in"
  assert spec.sign_in.config_refs == ()
  card = [i.summary for i in access_card(spec) if i.category == "Sign-in"]
  assert "sign-in" in card[0]


def test_a_service_level_manifest_gives_its_unit_a_secret(tmp_path):
  spec = spec_of(tmp_path, SERVICE)

  secret = spec.config["sign_in_secret"]
  assert (secret.secret, secret.generated, secret.section) == (True, True, "advanced")
  answers = spec.run_units["answers"].environment
  assert answers["KLSO_SIGN_IN_SECRET"] == "${sign_in_secret}"
  assert "KLSO_SIGN_IN_SECRET" not in spec.run_units["main"].environment
  card = [(i.level, i.category, i.summary) for i in access_card(spec)]
  assert (
    "info",
    "Inbound",
    "sign-in: answers:9100/tcp, private to kelso (sign_in)",
  ) in card
  assert any(
    level == "caution" and "sign-in service on answers" in summary
    for level, _, summary in card
  )


def test_sign_in_test_does_not_run_a_session_command(kelso_env):
  _load(kelso_env, SESSION)

  result = kelso_env.run("sign-in", "test", APP, "alice")

  assert result.returncode == 0, result.stderr
  assert "does not run it" in result.stdout
