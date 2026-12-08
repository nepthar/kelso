from urllib.parse import parse_qs, urlsplit

import db
import server
import throttle
from conftest import MEALIE, WIKI, add_app

AUTH = "http://auth.local"


def setup_mealie(tmp_path, account="family"):
  add_app(tmp_path, "mealie", MEALIE)
  db.set_access("net.klso.mealie", "gateway")
  db.add_passcode("net.klso.mealie", "kitchen", "123456", account)


def forward_auth(client, host, cookie="", accept="text/html"):
  headers = {
    "x-forwarded-host": host,
    "x-forwarded-uri": "/recipes?x=1",
    "x-forwarded-proto": "http",
    "x-forwarded-for": "10.0.0.9",
    "accept": accept,
  }
  if cookie:
    headers["cookie"] = cookie
  return client.get("http://main:8000/forward-auth", headers=headers)


def post_passcode(client, location, passcode, origin=AUTH):
  query = parse_qs(urlsplit(location).query)
  data = {"app": query["app"][0], "return": query["return"][0], "passcode": passcode}
  headers = {"origin": origin, "x-forwarded-for": "10.0.0.9"}
  return client.post(f"{AUTH}/sign-in", data=data, headers=headers)


def sign_in(client, host="mealie.local", passcode="123456", cookie="app_session=old"):
  """Signs in through the gateway; the host cookie and the callback response."""
  start = forward_auth(client, host)
  assert start.status_code == 302
  sent = post_passcode(client, start.headers["location"], passcode)
  assert sent.status_code == 303
  callback = client.get(sent.headers["location"], headers={"cookie": cookie})
  assert callback.status_code == 302
  return callback.cookies["kelso_gw_host"], callback


def test_sign_in_as_account(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, "mealie.local")
  location = start.headers["location"]
  assert location.startswith(f"{AUTH}/sign-in?")
  page = visitor.get(location)
  assert "This connection isn't encrypted" in page.text
  assert 'type="password"' in page.text

  token, callback = sign_in(visitor)
  assert callback.headers["location"] == "http://mealie.local/recipes?x=1"
  cookies = callback.headers.get_list("set-cookie")
  assert any(c.startswith("app_session=") and "Max-Age=0" in c for c in cookies)

  allowed = forward_auth(visitor, "mealie.local", f"kelso_gw_host={token}; a=1")
  assert allowed.status_code == 200
  assert allowed.headers["x-forwarded-user"] == "family"
  assert allowed.headers["x-mealie-reverse-proxy-secret"] == "s3"
  assert allowed.headers["cookie"] == "a=1"

  home = visitor.get(f"{AUTH}/")
  assert "Signed in to mealie at local with a passcode" in home.text


def test_pass_through_sends_only_cookies(gateway, visitor):
  setup_mealie(gateway, account=None)
  token, _ = sign_in(visitor)
  allowed = forward_auth(visitor, "mealie.local", f"kelso_gw_host={token}")
  assert allowed.status_code == 200
  assert "x-forwarded-user" not in allowed.headers
  assert "x-mealie-reverse-proxy-secret" not in allowed.headers
  assert "cookie" not in allowed.headers


def test_second_app_reuses_visitor_session_only_with_its_own_sign_in(gateway, visitor):
  setup_mealie(gateway)
  add_app(gateway, "wiki", WIKI)
  db.set_access("net.klso.wiki", "gateway")
  token, _ = sign_in(visitor)
  start = forward_auth(visitor, "wiki.local", f"kelso_gw_host={token}")
  assert start.status_code == 302
  page = visitor.get(start.headers["location"])
  assert page.status_code == 200 and "Sign in to wiki" in page.text


def test_replayed_code_is_refused(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, "mealie.local")
  sent = post_passcode(visitor, start.headers["location"], "123456")
  assert visitor.get(sent.headers["location"]).status_code == 302
  again = visitor.get(sent.headers["location"])
  assert again.headers["location"].startswith(f"{AUTH}/sign-in?")
  assert "kelso_gw_host" not in again.cookies


def test_bad_return_is_refused(gateway, visitor):
  setup_mealie(gateway)
  query = "app=net.klso.mealie&return=http://evil.local/"
  assert visitor.get(f"{AUTH}/sign-in?{query}").status_code == 400


def test_api_request_gets_401(gateway, visitor):
  setup_mealie(gateway)
  response = forward_auth(visitor, "mealie.local", accept="application/json")
  assert response.status_code == 401


def test_forward_auth_only_on_main(gateway, visitor):
  setup_mealie(gateway)
  assert visitor.get(f"{AUTH}/forward-auth").status_code == 404


def test_throttle_refuses_right_passcode(gateway, visitor):
  setup_mealie(gateway)
  location = forward_auth(visitor, "mealie.local").headers["location"]
  for _ in range(3):
    assert post_passcode(visitor, location, "000000").status_code == 401
  refused = post_passcode(visitor, location, "123456")
  assert refused.status_code == 429
  assert "Too many wrong attempts for mealie" in refused.text


def test_origin_check(gateway, visitor):
  setup_mealie(gateway)
  location = forward_auth(visitor, "mealie.local").headers["location"]
  sent = post_passcode(visitor, location, "123456", origin="http://evil.local")
  assert sent.status_code == 403


def test_deleting_passcode_ends_its_sign_ins(gateway, visitor):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  pid = db.passcodes()[0]["id"]
  db.delete_passcode(pid)
  assert (
    forward_auth(visitor, "mealie.local", f"kelso_gw_host={token}").status_code == 302
  )


def test_removed_app_file_ends_sign_ins(gateway, visitor):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  (gateway / "apps" / "mealie.toml").unlink()
  server.reload()
  assert db.q("SELECT * FROM sign_ins") == []
  assert db.passcodes()


def test_sign_out(gateway, visitor):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  out = visitor.post(f"{AUTH}/sign-out", headers={"origin": AUTH})
  assert out.status_code == 303
  assert (
    forward_auth(visitor, "mealie.local", f"kelso_gw_host={token}").status_code == 302
  )


ENTRY = 'entry_path = "/login?redirect=${return_path}"\n'


def test_a_sign_in_as_lands_on_the_apps_entry_path(gateway, visitor):
  add_app(gateway, "mealie", MEALIE + ENTRY)
  db.set_access("net.klso.mealie", "gateway")
  db.add_passcode("net.klso.mealie", "kitchen", "123456", "family")

  _, callback = sign_in(visitor)

  assert (
    callback.headers["location"]
    == "http://mealie.local/login?redirect=%2Frecipes%3Fx%3D1"
  )


def test_a_pass_through_ignores_the_entry_path(gateway, visitor):
  add_app(gateway, "mealie", MEALIE + ENTRY)
  db.set_access("net.klso.mealie", "gateway")
  db.add_passcode("net.klso.mealie", "door", "123456", None)

  _, callback = sign_in(visitor)

  assert callback.headers["location"] == "http://mealie.local/recipes?x=1"


def test_uppercase_host_with_port_and_bare_template_vars(gateway, visitor):
  bare = MEALIE.replace("${proxy_secret}", "$proxy_secret") + (
    'entry_path = "/login?redirect=$return_path"\n'
  )
  add_app(gateway, "mealie", bare)
  db.set_access("net.klso.mealie", "gateway")
  db.add_passcode("net.klso.mealie", "kitchen", "123456", "family")

  start = forward_auth(visitor, "MEALIE.LOCAL:80")
  assert start.status_code == 302
  sent = post_passcode(visitor, start.headers["location"], "123456")
  assert sent.status_code == 303
  callback = visitor.get(sent.headers["location"])
  assert (
    callback.headers["location"]
    == "http://mealie.local/login?redirect=%2Frecipes%3Fx%3D1"
  )
  token = callback.cookies["kelso_gw_host"]
  allowed = forward_auth(visitor, "MEALIE.LOCAL:80", f"kelso_gw_host={token}")
  assert allowed.status_code == 200
  assert allowed.headers["x-mealie-reverse-proxy-secret"] == "s3"
  assert throttle.failures == {}


def test_entry_path_does_not_loop_when_already_on_entry_path(gateway, visitor):
  add_app(gateway, "mealie", MEALIE + ENTRY)
  db.set_access("net.klso.mealie", "gateway")
  db.add_passcode("net.klso.mealie", "kitchen", "123456", "family")

  ret = "http://mealie.local/login?redirect=%2Frecipes"
  sent = visitor.post(
    f"{AUTH}/sign-in",
    data={"app": "net.klso.mealie", "return": ret, "passcode": "123456"},
    headers={"origin": AUTH},
  )
  callback = visitor.get(sent.headers["location"])
  assert callback.headers["location"] == ret
