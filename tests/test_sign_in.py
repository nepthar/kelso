import json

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
[sign_in.main]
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
[sign_in.main]
level = "session"
command = "sign-in"
accounts = ["alice"]
"""
)


def test_a_header_level_manifest_parses(tmp_path):
  spec = spec_of(tmp_path, HEADER)

  assert spec.routes["main"].sign_in.level == "header"
  assert spec.routes["main"].sign_in.config_refs == ("proxy_secret",)
  assert ("info", "Sign-in") in [(i.level, i.category) for i in access_card(spec)]


def test_a_manifest_without_sign_in_has_none(tmp_path):
  assert spec_of(tmp_path, BASE).routes["main"].sign_in is None


@pytest.mark.parametrize(
  "sign_in, error",
  [
    ('level = "header"', 'level "header" needs user_header'),
    (
      'level = "header"\nuser_header = "X-User"\nhandoff_page = "h.html"',
      "sign_in.main.handoff_page",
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
    ('level = "handoff"', "sign_in.main.level"),
    (
      'level = "header"\nuser_header = "X-User"\nheaders = { X-S = "${nope}" }',
      "references ${nope}",
    ),
    ('level = "credential"', "sign_in.main.level"),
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
    ('level = "header"\nuser_header = "X User"', "sign_in.main.user_header"),
    ('level = "session"\ncommand = "sign-in"\nopen_paths = ["/"]', "whole app"),
    ('level = "session"\ncommand = "sign-in"\nopen_paths = [""]', "whole app"),
    ('level = "session"\ncommand = "sign-in"\nlogin_paths = ["/"]', "whole app"),
    (
      'open_paths = ["/api/"]\n[sign_in.main.check]\npath = "me"\nheaders = ["X-T"]',
      "check.path must be a path",
    ),
    ('open_paths = ["/api/"]\n[sign_in.main.check]\npath = "/me"', "check needs"),
    ('[sign_in.main.check]\npath = "/me#x"\nquery = ["k"]', "check.path must be"),
    ('[sign_in.main.check]\npath = "/m\u00e9"\nquery = ["k"]', "check.path must be"),
    ('[sign_in.main.check]\npath = "/me"\nheaders = ["Cookie"]', "cannot hold Cookie"),
    ('[sign_in.main.check]\npath = "/me"\nheaders = ["host"]', "cannot hold host"),
    (
      'level = "header"\nuser_header = "X-User"\n'
      '[sign_in.main.check]\npath = "/me"\nheaders = ["x-user"]',
      "a gateway sends itself",
    ),
    ('[sign_in.main.check]\npath = "/me"\nquery = ["a b"]', "parameter name"),
    ('open_paths = ["/a/"]\n[sign_in.other]\nopen_paths = ["/a/"]', "not a route"),
  ],
)
def test_a_sign_in_section_that_does_not_fit_its_level_is_refused(
  tmp_path, sign_in, error
):
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}{COMMAND}\n[sign_in.main]\n{sign_in}\n")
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
    "/*/api",
    "/api/*/",
    "/api/**/x",
    "/api/x*/y",
    "/api;x",
    "/api\\x",
    "/my api",
    "/api/a+b",
    "/api/a@b",
    "/api/a(1)",
  ],
)
@pytest.mark.parametrize("key", ["open_paths", "login_paths"])
def test_an_open_path_that_is_not_a_plain_prefix_is_refused(tmp_path, path, key):
  sign_in = f'level = "session"\ncommand = "sign-in"\n{key} = [{path!r}]'
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}{COMMAND}\n[sign_in.main]\n{sign_in}\n")
  assert f"{key} entry" in str(raised.value)
  assert "must be a path prefix" in str(raised.value)


@pytest.mark.parametrize("key", ["open_paths", "login_paths"])
def test_an_open_path_in_upper_case_is_refused(tmp_path, key):
  sign_in = f'level = "session"\ncommand = "sign-in"\n{key} = ["/Users/Login"]'
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}{COMMAND}\n[sign_in.main]\n{sign_in}\n")
  assert "matches paths in lower case: write '/users/login'" in str(raised.value)


def test_open_paths_are_on_the_access_card(tmp_path):
  spec = spec_of(tmp_path, SESSION + 'open_paths = ["/api/", "/.well-known"]\n')

  assert spec.routes["main"].sign_in.open_paths == ["/api/", "/.well-known"]
  card = [(i.level, i.summary) for i in access_card(spec) if i.category == "Sign-in"]
  assert ("caution", "open without gateway sign-in: /api/, /.well-known") in card


LOGIN_CARD = (
  "caution",
  "open for the app's own sign-in, throttled by a gateway: /users/login",
)


@pytest.mark.parametrize(
  "paths, card",
  [
    ('open_paths = ["/api/"]', [("caution", "open without gateway sign-in: /api/")]),
    ('login_paths = ["/users/login"]', [LOGIN_CARD]),
    (
      'open_paths = ["/api/"]\nlogin_paths = ["/users/login"]',
      [("caution", "open without gateway sign-in: /api/"), LOGIN_CARD],
    ),
  ],
)
def test_open_and_login_paths_alone_need_no_level(tmp_path, paths, card):
  spec = spec_of(tmp_path, BASE + f"\n[sign_in.main]\n{paths}\n")

  assert spec.routes["main"].sign_in.level is None
  items = [(i.level, i.summary) for i in access_card(spec) if i.category == "Sign-in"]
  assert items == card


@pytest.mark.parametrize(
  "sign_in, error",
  [
    ("", "needs a level, open_paths, login_paths or check"),
    ("open_paths = []", "needs a level, open_paths, login_paths or check"),
    ('login_paths = ["/login"]\ncommand = "sign-in"', "command needs a level"),
    ('open_paths = ["/api/"]\nuser_header = "X-User"', "user_header needs a level"),
    ('open_paths = ["/api/"]\ncommand = "sign-in"', "command needs a level"),
    ('open_paths = ["/api/"]\naccounts = ["a"]', "accounts needs a level"),
  ],
)
def test_a_sign_in_section_without_a_level_holds_only_paths(tmp_path, sign_in, error):
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}{COMMAND}\n[sign_in.main]\n{sign_in}\n")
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
  assert "admin" not in result.stderr


@pytest.mark.parametrize("account", ["", "a\nb", "a\x0bb", "Łukasz"])
def test_an_account_a_header_cannot_carry_is_refused(kelso_env, account):
  _load(kelso_env, HEADER)

  result = kelso_env.run("sign-in", "test", APP, account)

  assert result.returncode != 0
  assert "app account" in result.stderr


def test_an_account_may_have_latin_1_letters(kelso_env):
  _load(kelso_env, HEADER)

  result = kelso_env.run("sign-in", "test", APP, "José")

  assert "X-Forwarded-User: José" in result.stdout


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
  assert "no [sign_in.<route>] with a level" in result.stderr


def test_a_session_level_manifest_parses(tmp_path):
  spec = spec_of(tmp_path, SESSION)

  assert spec.routes["main"].sign_in.command == "sign-in"
  assert spec.routes["main"].sign_in.config_refs == ()
  card = [i.summary for i in access_card(spec) if i.category == "Sign-in"]
  assert "sign-in" in card[0]


def test_sign_in_test_does_not_run_a_session_command(kelso_env):
  _load(kelso_env, SESSION)

  result = kelso_env.run("sign-in", "test", APP, "alice")

  assert result.returncode == 0, result.stderr
  assert "does not run it" in result.stdout


TWO_ROUTES = (
  HEADER.replace(
    'routes = { main = { port = "9000" } }',
    'routes = { main = { port = "9000" }, admin = { port = "9001" } }',
  )
  + COMMAND
  + """
[sign_in.admin]
level = "session"
command = "sign-in"
"""
)


def test_each_route_has_its_own_sign_in(kelso_env, tmp_path):
  _load(kelso_env, TWO_ROUTES)

  unsure = kelso_env.run("sign-in", "test", APP, "family")
  main = kelso_env.run("sign-in", "test", APP, "family", "--route", "main")
  admin = kelso_env.run("sign-in", "test", APP, "family", "--route", "admin")
  nowhere = kelso_env.run("sign-in", "test", APP, "family", "--route", "nope")

  assert unsure.returncode != 0 and "--route: main, admin" in unsure.stderr
  assert main.stdout.splitlines()[0] == "X-Forwarded-User: family"
  assert f"kelso cmd {APP} sign-in" in admin.stdout
  assert nowhere.returncode != 0 and "has no route 'nope'" in nowhere.stderr
  card = [
    i for i in access_card(spec_of(tmp_path, TWO_ROUTES)) if i.category == "Sign-in"
  ]
  assert [(i.source, i.summary.split(" level")[0]) for i in card] == [
    (("sign_in", "main"), "route main: header"),
    (("sign_in", "admin"), "route admin: session"),
  ]


def test_ending_a_session_of_an_app_not_loaded_is_done(kelso_env):
  ask = '{"do": "%s", "app": "%s", "route": "main", "session_id": "s1"}'
  ended = kelso_env.run("sign-in", "answer", input=ask % ("end", APP))
  assert ended.returncode == 0 and json.loads(ended.stdout) == {}
  started = kelso_env.run("sign-in", "answer", input=ask % ("start", APP))
  assert started.returncode == 1 and "No loaded app" in started.stdout
