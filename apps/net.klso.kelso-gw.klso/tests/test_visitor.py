import asyncio
from urllib.parse import parse_qs, urlsplit

import db
import pytest
from conftest import MEALIE_SIGN_IN, add_mealie, add_wiki

AUTH = "https://auth.example.com"
MEALIE_HOST = "mealie.example.com"
WIKI_HOST = "wiki.example.com"
STATE = "__Host-kelso_gw_state"


def setup_mealie(gw, account="family"):
  add_mealie(gw)
  gw.store.set_auth("net.klso.mealie", True)
  asyncio.run(gw.store.add_passcode("net.klso.mealie", "kitchen", "123456", account))


def forward_auth(client, host, cookie="", accept="text/html"):
  headers = {
    "x-forwarded-host": host,
    "x-forwarded-uri": "/recipes?x=1",
    "x-forwarded-proto": "https",
    "x-forwarded-for": "10.0.0.9",
    "accept": accept,
  }
  if cookie:
    headers["cookie"] = cookie
  return client.get("http://main:8000/forward-auth", headers=headers)


def state_cookie(start):
  """The Cookie header's part for the state a redirect to sign-in gave the browser."""
  return f"{STATE}={start.cookies[STATE]}"


def asked(start):
  """The fields a redirect to sign-in asks the sign-in form to send back."""
  query = parse_qs(urlsplit(start.headers["location"]).query)
  return {name: query[name][0] for name in ("app", "return", "state")}


def post_passcode(client, start, passcode, origin=AUTH):
  data = asked(start) | {"passcode": passcode}
  headers = {"origin": origin, "x-forwarded-for": "10.0.0.9"}
  return client.post(f"{AUTH}/sign-in", data=data, headers=headers)


def sign_in(client, host=MEALIE_HOST, passcode="123456", cookie="app_session=old"):
  """Signs in through the gateway; the host cookie value and the callback response."""
  start = forward_auth(client, host)
  assert start.status_code == 302
  sent = post_passcode(client, start, passcode)
  assert sent.status_code == 303
  callback = client.get(
    sent.headers["location"], headers={"cookie": f"{cookie}; {state_cookie(start)}"}
  )
  assert callback.status_code == 302
  return callback.cookies["__Host-kelso_gw_host"], callback


def test_sign_in_as_account(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  location = start.headers["location"]
  assert location.startswith(f"{AUTH}/sign-in?")
  page = visitor.get(location)
  assert 'type="password"' in page.text

  token, callback = sign_in(visitor)
  assert callback.headers["location"] == f"https://{MEALIE_HOST}/recipes?x=1"
  assert callback.headers["clear-site-data"] == '"storage"'
  cookies = callback.headers.get_list("set-cookie")
  assert any(c.startswith("app_session=") and "Max-Age=0" in c for c in cookies)
  [host_cookie] = [c for c in cookies if c.startswith("__Host-kelso_gw_host=")]
  assert (
    "Secure" in host_cookie and "Path=/" in host_cookie and "Max-Age=" in host_cookie
  )
  assert "Domain" not in host_cookie

  allowed = forward_auth(visitor, MEALIE_HOST, f"__Host-kelso_gw_host={token}; a=1")
  assert allowed.status_code == 200
  assert allowed.headers["x-forwarded-user"] == "family"
  assert allowed.headers["x-mealie-reverse-proxy-secret"] == "s3"
  assert allowed.headers["cookie"] == "a=1"
  assert forward_auth(visitor, MEALIE_HOST, f"kelso_gw_host={token}").status_code == 302

  home = visitor.get(f"{AUTH}/")
  assert (
    "Accessing" in home.text
    and f'href="https://{MEALIE_HOST}/.kelso/open"' in home.text
  )


def test_pass_through_sends_only_cookies(gateway, visitor):
  setup_mealie(gateway, account=None)
  token, _ = sign_in(visitor)
  allowed = forward_auth(visitor, MEALIE_HOST, f"__Host-kelso_gw_host={token}")
  assert allowed.status_code == 200
  assert "x-forwarded-user" not in allowed.headers
  assert "x-mealie-reverse-proxy-secret" not in allowed.headers
  assert "cookie" not in allowed.headers


def test_second_app_reuses_visitor_session_only_with_its_own_sign_in(gateway, visitor):
  setup_mealie(gateway)
  add_wiki(gateway)
  gateway.store.set_auth("net.klso.wiki", True)
  token, _ = sign_in(visitor)
  start = forward_auth(visitor, WIKI_HOST, f"__Host-kelso_gw_host={token}")
  assert start.status_code == 302
  page = visitor.get(start.headers["location"])
  assert page.status_code == 200 and "Sign in to wiki" in page.text


def test_replayed_code_is_refused(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = post_passcode(visitor, start, "123456")
  assert visitor.get(sent.headers["location"]).status_code == 302
  again = visitor.get(sent.headers["location"])
  assert again.headers["location"].startswith(f"{AUTH}/sign-in?")
  assert "__Host-kelso_gw_host" not in again.cookies


def test_bad_or_http_return_is_refused(gateway, visitor):
  setup_mealie(gateway)
  assert (
    visitor.get(
      f"{AUTH}/sign-in?app=net.klso.mealie&return=https://evil.example.com/"
    ).status_code
    == 400
  )
  assert (
    visitor.get(
      f"{AUTH}/sign-in?app=net.klso.mealie&return=http://{MEALIE_HOST}/"
    ).status_code
    == 400
  )
  assert (
    visitor.get(
      f"{AUTH}/sign-in?app=net.klso.mealie&return=https://{MEALIE_HOST}:8443/"
    ).status_code
    == 400
  )


def test_route_put_again_during_the_passcode_check(gateway, visitor):
  setup_mealie(gateway)
  check = gateway.store.match_passcode

  async def check_while_kelso_puts_the_route(app, value):
    add_mealie(gateway)
    return await check(app, value)

  gateway.store.match_passcode = check_while_kelso_puts_the_route
  sent = post_passcode(visitor, forward_auth(visitor, MEALIE_HOST), "123456")

  assert sent.status_code == 303
  assert sent.headers["location"].startswith(f"https://{MEALIE_HOST}/.kelso/callback?")


def test_api_request_gets_401(gateway, visitor):
  setup_mealie(gateway)
  response = forward_auth(visitor, MEALIE_HOST, accept="application/json")
  assert response.status_code == 401


def test_forward_auth_only_on_main(gateway, visitor):
  setup_mealie(gateway)
  assert visitor.get(f"{AUTH}/forward-auth").status_code == 404


def test_throttle_refuses_right_passcode(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  for _ in range(3):
    assert post_passcode(visitor, start, "000000").status_code == 401
  refused = post_passcode(visitor, start, "123456")
  assert refused.status_code == 429
  assert "Too many wrong attempts for mealie" in refused.text


def test_wrong_passcodes_on_one_app_do_not_limit_another(gateway, visitor):
  setup_mealie(gateway)
  add_wiki(gateway)
  gateway.store.set_auth("net.klso.wiki", True)
  asyncio.run(gateway.store.add_passcode("net.klso.wiki", "w", "654321", None))
  start = forward_auth(visitor, MEALIE_HOST)
  for _ in range(3):
    assert post_passcode(visitor, start, "000000").status_code == 401
  assert post_passcode(visitor, start, "123456").status_code == 429
  wiki = forward_auth(visitor, WIKI_HOST)
  assert post_passcode(visitor, wiki, "654321").status_code == 303


def test_origin_check(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = post_passcode(visitor, start, "123456", origin="https://evil.example.com")
  assert sent.status_code == 403


def test_deleting_passcode_ends_its_sign_ins(gateway, visitor):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  pid = gateway.store.passcodes()[0]["id"]
  gateway.store.delete_passcode(pid)
  assert (
    forward_auth(visitor, MEALIE_HOST, f"__Host-kelso_gw_host={token}").status_code
    == 302
  )


def test_deleting_route_ends_sign_ins(gateway, visitor, api):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  assert api.delete("/api/routes/mealie").status_code == 200
  assert gateway.store.q("SELECT * FROM sign_ins") == []
  assert gateway.store.passcodes()


def test_sign_out(gateway, visitor):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  out = visitor.post(f"{AUTH}/sign-out", headers={"origin": AUTH})
  assert out.status_code == 303
  assert (
    forward_auth(visitor, MEALIE_HOST, f"__Host-kelso_gw_host={token}").status_code
    == 302
  )


def test_entry_path_landing_and_loop_guard(gateway, visitor):
  gateway.kelsod._transport = lambda method, path, payload=None, timeout=5: {
    "headers": {
      "X-Forwarded-User": payload["account"],
      "X-Mealie-Reverse-Proxy-Secret": "s3",
    },
    "entry_path": "/login?redirect=${return_path}",
  }
  setup_mealie(gateway)

  _, callback = sign_in(visitor)
  assert (
    callback.headers["location"]
    == f"https://{MEALIE_HOST}/login?redirect=%2Frecipes%3Fx%3D1"
  )

  # Already on /login does not loop.
  ret = f"https://{MEALIE_HOST}/login?redirect=%2Frecipes"
  start = forward_auth(visitor, MEALIE_HOST)
  sent = visitor.post(
    f"{AUTH}/sign-in",
    data=asked(start) | {"return": ret, "passcode": "123456"},
    headers={"origin": AUTH},
  )
  cb2 = visitor.get(sent.headers["location"], headers={"cookie": state_cookie(start)})
  assert cb2.headers["location"] == ret


def test_a_sign_in_is_finished_only_by_the_browser_that_started_it(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = post_passcode(visitor, start, "123456")
  # Another browser, sent the link: it holds no state, or its own.
  other = forward_auth(visitor, MEALIE_HOST)
  for cookie in ("", state_cookie(other)):
    refused = visitor.get(sent.headers["location"], headers={"cookie": cookie})
    assert refused.headers["location"].startswith(f"{AUTH}/sign-in?")
    assert "__Host-kelso_gw_host" not in refused.cookies
    sent = post_passcode(visitor, start, "123456")
  # A forged empty-state digest cannot match a browser with no state cookie.
  forged = visitor.post(
    f"{AUTH}/sign-in",
    data=asked(start) | {"state": db.digest(""), "passcode": "123456"},
    headers={"origin": AUTH},
  )
  refused = visitor.get(forged.headers["location"])
  assert refused.headers["location"].startswith(f"{AUTH}/sign-in?")
  assert "__Host-kelso_gw_host" not in refused.cookies
  # A browser sent to sign in again keeps the state it has.
  again = forward_auth(visitor, MEALIE_HOST, state_cookie(start))
  assert asked(again)["state"] == asked(start)["state"]


def test_an_app_that_cannot_be_asked_is_not_linked(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = post_passcode(visitor, start, "123456")

  def down(method, path, payload=None, timeout=5):
    raise OSError("no kelsod")

  gateway.kelsod._transport = down
  failed = visitor.get(
    sent.headers["location"], headers={"cookie": state_cookie(start)}
  )
  assert failed.status_code == 502 and "Could not sign you in to mealie" in failed.text
  assert gateway.store.q("SELECT * FROM host_links") == []


def test_pages_are_not_framed_or_kept(gateway, visitor):
  page = visitor.get(f"{AUTH}/")
  assert page.headers["x-frame-options"] == "DENY"
  assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
  assert page.headers["cache-control"] == "no-store"


def test_uppercase_host_with_port_and_clean_throttle(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, "MEALIE.EXAMPLE.COM:443")
  assert start.status_code == 302
  sent = post_passcode(visitor, start, "123456")
  assert sent.status_code == 303
  callback = visitor.get(
    sent.headers["location"], headers={"cookie": state_cookie(start)}
  )
  token = callback.cookies["__Host-kelso_gw_host"]
  allowed = forward_auth(
    visitor, "MEALIE.EXAMPLE.COM:443", f"__Host-kelso_gw_host={token}"
  )
  assert allowed.status_code == 200
  assert gateway.throttle.failures == {}


def test_a_paused_app_answers_that_it_is_paused_and_keeps_its_auth(gateway, visitor):
  setup_mealie(gateway)
  gateway.store.set_paused("net.klso.mealie", True)
  for path in ("/", "/recipes", "/.kelso/open"):
    paused = visitor.get(f"https://{MEALIE_HOST}{path}")
    assert paused.status_code == 503 and "mealie is paused" in paused.text
  assert visitor.get(f"https://{MEALIE_HOST}/static/gw.css").status_code == 200
  assert visitor.get(f"{AUTH}/").status_code == 200

  gateway.store.set_paused("net.klso.mealie", False)
  assert gateway.store.access("net.klso.mealie") == db.Access(auth=True)
  assert visitor.get(f"https://{MEALIE_HOST}/.kelso/open").status_code == 302


def setup_open_mealie(gw):
  setup_mealie(gw)
  sign_in = MEALIE_SIGN_IN | {"open_paths": ["/api/", "/.well-known"]}
  gw.store.put_route(
    "mealie",
    "net.klso.mealie",
    "example.com",
    "127.0.0.1",
    41003,
    "http",
    sign_in,
    "kelso",
  )


def ask_for(client, uri, cookie=""):
  headers = {"x-forwarded-host": MEALIE_HOST, "x-forwarded-uri": uri}
  if cookie:
    headers["cookie"] = cookie
  return client.get("http://main:8000/forward-auth", headers=headers)


@pytest.mark.parametrize(
  "uri",
  [
    "/api",
    "/api/",
    "/api/recipes?x=1",
    "/api/a?next=/../admin",
    "/api/caf%C3%A9",
    "/.well-known/x",
  ],
)
def test_an_open_path_passes_without_sign_in(gateway, visitor, uri):
  setup_open_mealie(gateway)
  response = ask_for(visitor, uri, "__Host-kelso_gw_state=s; app=1")

  assert response.status_code == 200
  assert response.headers["cookie"] == ""
  assert "x-forwarded-user" not in response.headers
  assert "x-mealie-reverse-proxy-secret" not in response.headers


@pytest.mark.parametrize(
  "uri",
  [
    "/apiary",
    "/API/x",
    "/",
    "api/x",
    "",
    "//api/x",
    "/api//x",
    "/api/../admin",
    "/api/./x",
    "/api/..",
    "/api/%2e%2e/admin",
    "/api/%2E%2E/admin",
    "/api%2F..%2Fadmin",
    "/api/%252e%252e/admin",
    "/api/..%5cadmin",
    "/api\\..\\admin",
    "/api/..;/admin",
    "/api/x%00",
    "/api/%c0%ae%c0%ae/admin",
    "/api/%C3",
    "/api/%ff",
  ],
)
def test_a_path_that_only_looks_open_needs_sign_in(gateway, visitor, uri):
  setup_open_mealie(gateway)
  assert ask_for(visitor, uri).status_code == 401


def test_a_signed_in_browser_keeps_its_sign_in_on_an_open_path(gateway, visitor):
  setup_open_mealie(gateway)
  token, _ = sign_in(visitor)
  cookie = f"__Host-kelso_gw_host={token}; app=1"
  response = ask_for(visitor, "/api/recipes", cookie)

  assert response.headers["x-forwarded-user"] == "family"
  assert response.headers["cookie"] == "app=1"


def test_a_route_puts_only_plain_open_paths(gateway, api, admin):
  payload = {
    "app": "net.klso.mealie",
    "domain": "example.com",
    "address": "127.0.0.1",
    "port": 41003,
    "sign_in": MEALIE_SIGN_IN | {"open_paths": ["/api/"]},
  }
  for bad in (["/"], ["/api/../x"], ["/a%2e"], "/api/", [1]):
    sign_in = MEALIE_SIGN_IN | {"open_paths": bad}
    assert (
      api.put("/api/routes/mealie", json=payload | {"sign_in": sign_in}).status_code
      == 400
    )
  assert api.put("/api/routes/mealie", json=payload).status_code == 200
  assert gateway.routes.by_host(MEALIE_HOST).open_paths == ["/api"]

  assert "open without sign-in" not in admin.get("/admin/routes").text
  gateway.store.set_auth("net.klso.mealie", True)
  assert "open without sign-in" in admin.get("/admin/routes").text


def test_a_passcode_only_app_leaves_its_open_paths_open(gateway, visitor):
  sign_in = {"level": None, "header_names": [], "accounts": [], "open_paths": ["/api/"]}
  gateway.store.put_route(
    "wiki", "net.klso.wiki", "example.com", "10.0.0.5", 41004, "http", sign_in, "kelso"
  )
  gateway.store.set_auth("net.klso.wiki", True)
  ask = {"x-forwarded-host": WIKI_HOST, "accept": "application/json"}

  def status(uri):
    headers = ask | {"x-forwarded-uri": uri}
    return visitor.get("http://main:8000/forward-auth", headers=headers).status_code

  assert status("/api/x") == 200
  assert status("/photos") == 401
