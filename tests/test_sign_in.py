import json

import pytest

from kelso.lib.access import access_card
from kelso.lib.manifest import (
  ClientAccess,
  ConfigError,
  DynamicAccounts,
  FixedAccounts,
  HeaderBrowserSignIn,
  SessionBrowserSignIn,
  SignInSpec,
  TokenCheck,
)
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
kind = "header"
user_header = "X-Forwarded-User"
headers = { X-Proxy-Secret = "${proxy_secret}" }
entry_path = "/login?redirect=${return_path}"
"""
)

COMMAND = """
[commands.sign-in]
cmd = "python /app/sign_in.py"

[commands.accounts]
cmd = "python /app/sign_in.py --list"
"""

SESSION = (
  BASE
  + COMMAND
  + """
[sign_in.main]
kind = "session"
accounts = ["alice"]

[sign_in.main.commands]
session = "sign-in"
"""
)


def test_a_header_level_manifest_parses(tmp_path):
  spec = spec_of(tmp_path, HEADER)

  sign_in = spec.routes["main"].sign_in
  assert sign_in.client is None
  assert isinstance(sign_in.browser, HeaderBrowserSignIn)
  assert sign_in.browser.config_refs == ("proxy_secret",)
  assert sign_in.browser.accounts is None
  assert ("info", "Sign-in") in [(i.level, i.category) for i in access_card(spec)]


def test_a_manifest_without_sign_in_has_none(tmp_path):
  assert spec_of(tmp_path, BASE).routes["main"].sign_in is None


@pytest.mark.parametrize(
  "sign_in, error",
  [
    ('kind = "header"', 'kind "header" needs user_header'),
    (
      'kind = "header"\nuser_header = "X-User"\nhandoff_page = "h.html"',
      "sign_in.main.handoff_page",
    ),
    (
      'kind = "header"\nuser_header = "X-User"\n[sign_in.main.commands]\nsession = "sign-in"',
      'commands.session is only for kind "session"',
    ),
    (
      'kind = "header"\nuser_header = "X-User"\n[sign_in.main.commands]',
      "commands needs session or accounts",
    ),
    (
      'kind = "header"\nuser_header = "X-User"\n[sign_in.main.commands]\naccounts = "nope"',
      "commands.accounts 'nope' is not declared in [commands]",
    ),
    (
      'kind = "header"\nuser_header = "X-User"\naccounts = ["a"]\n'
      '[sign_in.main.commands]\naccounts = "accounts"',
      "accounts and commands.accounts cannot both be set",
    ),
    ('kind = "session"', 'kind "session" needs commands.session'),
    (
      'kind = "session"\n[sign_in.main.commands]\nsession = "nope"',
      "commands.session 'nope' is not declared in [commands]",
    ),
    (
      'kind = "session"\nuser_header = "X-User"\n[sign_in.main.commands]\nsession = "sign-in"',
      'user_header is only for kind "header"',
    ),
    (
      'kind = "session"\nentry_path = "/web/"\n[sign_in.main.commands]\nsession = "sign-in"',
      'entry_path is only for kind "header"',
    ),
    ('kind = "handoff"', "sign_in.main.kind"),
    (
      'kind = "header"\nuser_header = "X-User"\nheaders = { X-S = "${nope}" }',
      "references ${nope}",
    ),
    ('kind = "credential"', "sign_in.main.kind"),
    (
      'kind = "header"\nuser_header = "X-User"\nentry_path = "login"',
      "entry_path must be a path starting with a single /",
    ),
    (
      'kind = "header"\nuser_header = "X-User"\nentry_path = "//evil.com"',
      "entry_path must be a path starting with a single /",
    ),
    (
      'kind = "header"\nuser_header = "X-User"\n'
      'entry_path = "/login?next=${proxy_secret}"',
      "it can only use ${return_path}",
    ),
    ('kind = "header"\nuser_header = "X User"', "sign_in.main.user_header"),
    (
      'kind = "session"\nopen_paths = ["/"]\n[sign_in.main.commands]\nsession = "sign-in"',
      "whole app",
    ),
    (
      'kind = "session"\nopen_paths = [""]\n[sign_in.main.commands]\nsession = "sign-in"',
      "whole app",
    ),
    (
      'kind = "session"\nlogin_paths = ["/"]\n[sign_in.main.commands]\nsession = "sign-in"',
      "whole app",
    ),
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
      'kind = "header"\nuser_header = "X-User"\n'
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
  sign_in = f'kind = "session"\n{key} = [{path!r}]\n[sign_in.main.commands]\nsession = "sign-in"'
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}{COMMAND}\n[sign_in.main]\n{sign_in}\n")
  assert f"{key} entry" in str(raised.value)
  assert "must be a path prefix" in str(raised.value)


@pytest.mark.parametrize("key", ["open_paths", "login_paths"])
def test_an_open_path_in_upper_case_is_refused(tmp_path, key):
  sign_in = (
    f'kind = "session"\n{key} = ["/Users/Login"]\n'
    '[sign_in.main.commands]\nsession = "sign-in"'
  )
  with pytest.raises(ConfigError) as raised:
    spec_of(tmp_path, f"{BASE}{COMMAND}\n[sign_in.main]\n{sign_in}\n")
  assert "matches paths in lower case: write '/users/login'" in str(raised.value)


def test_open_paths_are_on_the_access_card(tmp_path):
  manifest = SESSION.replace(
    'accounts = ["alice"]',
    'accounts = ["alice"]\nopen_paths = ["/api/", "/.well-known"]',
  )
  spec = spec_of(tmp_path, manifest)

  sign_in = spec.routes["main"].sign_in
  assert sign_in.browser is not None
  assert sign_in.client.open_paths == ("/api/", "/.well-known")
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
def test_open_and_login_paths_alone_need_no_kind(tmp_path, paths, card):
  spec = spec_of(tmp_path, BASE + f"\n[sign_in.main]\n{paths}\n")

  assert spec.routes["main"].sign_in.browser is None
  assert spec.routes["main"].sign_in.client is not None
  items = [(i.level, i.summary) for i in access_card(spec) if i.category == "Sign-in"]
  assert items == card


@pytest.mark.parametrize(
  "sign_in, error",
  [
    ("", "needs a kind, open_paths, login_paths or check"),
    ("open_paths = []", "needs a kind, open_paths, login_paths or check"),
    (
      'login_paths = ["/login"]\n[sign_in.main.commands]\nsession = "sign-in"',
      "commands needs a kind",
    ),
    ('open_paths = ["/api/"]\nuser_header = "X-User"', "user_header needs a kind"),
    (
      'open_paths = ["/api/"]\n[sign_in.main.commands]\naccounts = "accounts"',
      "commands needs a kind",
    ),
    ('open_paths = ["/api/"]\naccounts = ["a"]', "accounts needs a kind"),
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


@pytest.mark.parametrize("app_account", ["", "a\nb", "a\x0bb", "Łukasz"])
def test_an_account_a_header_cannot_carry_is_refused(kelso_env, app_account):
  _load(kelso_env, HEADER)

  result = kelso_env.run("sign-in", "test", APP, app_account)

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
  assert "no [sign_in.<route>] with a kind" in result.stderr


def test_a_session_level_manifest_parses(tmp_path):
  spec = spec_of(tmp_path, SESSION)

  sign_in = spec.routes["main"].sign_in
  assert sign_in.client is None
  assert sign_in.browser == SessionBrowserSignIn(
    command="sign-in", accounts=FixedAccounts(("alice",))
  )
  card = [i.summary for i in access_card(spec) if i.category == "Sign-in"]
  assert "sign-in" in card[0]


def test_a_header_route_can_declare_an_accounts_command(tmp_path):
  manifest = (
    HEADER
    + COMMAND
    + """
[sign_in.main.commands]
accounts = "accounts"
"""
  )
  spec = spec_of(tmp_path, manifest)

  sign_in = spec.routes["main"].sign_in
  assert sign_in.client is None
  assert isinstance(sign_in.browser, HeaderBrowserSignIn)
  assert sign_in.browser.accounts == DynamicAccounts("accounts")
  card = [i.summary for i in access_card(spec) if i.category == "Sign-in"]
  assert "accounts to list accounts" in card[0]


def test_sign_in_adt_rejects_invalid_states():
  with pytest.raises(ValueError):
    SignInSpec()
  with pytest.raises(ValueError):
    FixedAccounts(())
  with pytest.raises(ValueError):
    TokenCheck("/me")
  with pytest.raises(ValueError):
    ClientAccess()
  with pytest.raises(ValueError):
    SignInSpec(
      HeaderBrowserSignIn("X-User"),
      ClientAccess(check=TokenCheck("/me", headers=("x-user",))),
    )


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
kind = "session"

[sign_in.admin.commands]
session = "sign-in"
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
  assert [(i.source, i.summary.split(" —")[0]) for i in card] == [
    (("sign_in", "main"), "route main: kind header"),
    (("sign_in", "admin"), "route admin: kind session"),
  ]


def test_ending_a_session_of_an_app_not_loaded_is_done(kelso_env):
  ask = '{"do": "%s", "app": "%s", "route": "main", "app_session_id": "s1"}'
  ended = kelso_env.run("sign-in", "answer", input=ask % ("end", APP))
  assert ended.returncode == 0 and json.loads(ended.stdout) == {}
  started = kelso_env.run("sign-in", "answer", input=ask % ("start", APP))
  assert started.returncode == 1 and "No loaded app" in started.stdout
