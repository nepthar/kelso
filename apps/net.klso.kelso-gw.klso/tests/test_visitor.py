import asyncio
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import check
import db
import pyotp
import pytest
import throttle as limits
import web
from conftest import (
  LAN,
  MEALIE_SIGN_IN,
  add_account,
  add_mealie,
  add_wiki,
  assert_our_cookie,
  grant_account,
  sent_from,
  set_network,
)
from page_checks import check_page
from starlette.requests import Request
from starlette.testclient import TestClient

import apps

AUTH = "https://home.example.com"
MEALIE_HOST = "mealie.example.com"
WIKI_HOST = "wiki.example.com"
STATE = "__Host-kelso_gw_state"
INTERNET = sent_from("203.0.113.7")
PASSWORD = "long enough"


def setup_mealie(gw, app_account="family"):
  add_mealie(gw)
  uid = add_account(gw.store, "kitchen", "Kitchen", PASSWORD)
  grant_account(gw.policy, "net.klso.mealie", "mealie.example.com", uid, app_account)
  return uid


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
  return f"{STATE}={start.cookies[STATE]}"


def asked(start):
  query = parse_qs(urlsplit(start.headers["location"]).query)
  return {name: query[name][0] for name in ("app", "return", "state")}


def post_password(client, start, password, origin=AUTH, address="10.0.0.9", code=""):
  data = asked(start) | {"username": "kitchen", "password": password, "code": code}
  headers = {"origin": origin} | sent_from(address)
  return client.post(f"{AUTH}/domain-sign-in", data=data, headers=headers)


def sign_in(client, host=MEALIE_HOST, password=PASSWORD, cookie="app_session=old"):
  start = forward_auth(client, host)
  assert start.status_code == 302
  sent = post_password(client, start, password)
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
  assert_our_cookie(start, "__Host-kelso_gw_state=")
  assert_our_cookie(post_password(visitor, start, PASSWORD), "__Host-kelso_gw=")

  token, callback = sign_in(visitor)
  assert callback.headers["location"] == f"https://{MEALIE_HOST}/recipes?x=1"
  assert callback.headers["clear-site-data"] == '"storage"'
  cookies = callback.headers.get_list("set-cookie")
  assert any(c.startswith("app_session=") and "Max-Age=0" in c for c in cookies)
  assert_our_cookie(callback, "__Host-kelso_gw_host=")

  allowed = forward_auth(visitor, MEALIE_HOST, f"__Host-kelso_gw_host={token}; a=1")
  assert allowed.status_code == 200
  assert allowed.headers["x-forwarded-user"] == "family"
  assert allowed.headers["x-mealie-reverse-proxy-secret"] == "s3"
  assert allowed.headers["cookie"] == "a=1"
  assert forward_auth(visitor, MEALIE_HOST, f"kelso_gw_host={token}").status_code == 302

  home = visitor.get(f"{AUTH}/")
  assert f'href="https://{MEALIE_HOST}/.kelso/open"' in home.text


def test_an_app_slow_to_sign_a_visitor_in_is_not_waited_for(
  gateway, visitor, monkeypatch, caplog
):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  gateway.kelsod.clear_cache("net.klso.mealie")
  answer = gateway.kelsod._transport

  def slow(*args, **kwargs):
    time.sleep(0.3)
    return answer(*args, **kwargs)

  gateway.kelsod._transport = slow
  monkeypatch.setattr("visitor.SIGN_IN_SECONDS", 0.05)
  late = forward_auth(visitor, MEALIE_HOST, f"__Host-kelso_gw_host={token}")
  assert late.status_code == 504 and "took too long" in late.text
  assert "net.klso.mealie took over 0.05s to sign a visitor in" in caplog.text


def test_kelsod_refusing_a_sign_in_is_a_refusal_not_a_failure(
  gateway, visitor, admin, monkeypatch
):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)

  async def refuse(*args, **kwargs):
    raise apps.Refused("no such account")

  monkeypatch.setattr(gateway.kelsod, "start_sign_in", refuse)
  for _ in range(30):
    refused = forward_auth(visitor, MEALIE_HOST, f"__Host-kelso_gw_host={token}")
  assert refused.status_code == 403 and "Could not sign you in." in refused.text
  assert "no such account" not in refused.text
  # Asking again adds no rows, and pushes nothing else out of the log.
  saved = {r["kind"]: r["reason"] for r in gateway.store.recent_sign_ins()}
  assert saved["app_account"] is None and "admin" in saved
  assert (
    len(gateway.store.q("SELECT * FROM sign_in_attempts WHERE kind = 'app_account'"))
    == 1
  )
  gateway.metrics._auth_log = None
  page = " ".join(admin.get("/admin/status/now").text.split())
  assert "mealie rejected signing in kitchen as user <code>family</code>" in page
  assert "no such account" not in page


def test_an_unclear_address_is_refused_before_its_host_is_looked_up(visitor):
  assert ask_for(visitor, "/a//b", host="nope.example.com").status_code == 400
  assert ask_for(visitor, "/a", host="nope.example.com").status_code == 403


def test_pass_through_sends_only_cookies(gateway, visitor):
  setup_mealie(gateway, app_account=None)
  token, _ = sign_in(visitor)
  allowed = forward_auth(visitor, MEALIE_HOST, f"__Host-kelso_gw_host={token}")
  assert allowed.status_code == 200
  assert "x-forwarded-user" not in allowed.headers
  assert "x-mealie-reverse-proxy-secret" not in allowed.headers
  assert allowed.headers["cookie"] == ""


def test_second_app_needs_its_own_grant(gateway, visitor):
  setup_mealie(gateway)
  add_wiki(gateway)
  token, _ = sign_in(visitor)
  # No account has the wiki at all, so there is no sign-in to send them to.
  page = forward_auth(visitor, WIKI_HOST, f"__Host-kelso_gw_host={token}")
  assert page.status_code == 403 and "Access denied." in page.text
  other = add_account(gateway.store, "maria", "", "long enough")
  grant_account(gateway.policy, "net.klso.wiki", WIKI_HOST, other, None)
  start = forward_auth(visitor, WIKI_HOST, f"__Host-kelso_gw_host={token}")
  assert start.status_code == 302
  page = visitor.get(start.headers["location"])
  assert page.status_code == 403 and "has not been granted access" in page.text


def test_replayed_code_is_refused(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = post_password(visitor, start, PASSWORD)
  same_browser = {"cookie": state_cookie(start)}
  first = visitor.get(sent.headers["location"], headers=same_browser)
  assert first.headers["location"] == f"https://{MEALIE_HOST}/recipes?x=1"
  assert "__Host-kelso_gw_host" in first.cookies
  again = visitor.get(sent.headers["location"], headers=same_browser)
  assert again.headers["location"].startswith(f"{AUTH}/sign-in?")
  assert "__Host-kelso_gw_host" not in again.cookies


@pytest.mark.parametrize(
  "ret",
  [
    "https://evil.example.com/",
    "https://[invalid/",
    f"http://{MEALIE_HOST}/",
    f"https://{MEALIE_HOST}:8443/",
    f"https://{MEALIE_HOST}",
    f"//{MEALIE_HOST}/",
    f"https://evil@{MEALIE_HOST}/",
    f"https://{MEALIE_HOST}\\@evil.example.com/",
    f"https://{MEALIE_HOST}.evil.example.com/",
    f"https://{MEALIE_HOST}/\r\nSet-Cookie: x=1",
    f"https://{MEALIE_HOST}//evil.example.com/",
    f"https://{MEALIE_HOST}/\\evil.example.com/",
    f"https://{MEALIE_HOST}/\t/evil.example.com/",
    f"https://{MEALIE_HOST}/\x0b/evil.example.com/",
    f"https://{MEALIE_HOST}/foo\tbar",
    f"https://{MEALIE_HOST}/?x=\x00",
    f" https://{MEALIE_HOST}/",
    f"\x00https://{MEALIE_HOST}/",
  ],
)
def test_a_return_address_off_the_apps_own_https_host_is_refused(gateway, visitor, ret):
  setup_mealie(gateway)
  query = {"app": "net.klso.mealie", "return": ret}
  assert visitor.get(f"{AUTH}/sign-in", params=query).status_code == 400


def test_route_put_again_during_the_password_check(gateway, visitor):
  setup_mealie(gateway)
  check = gateway.store.check_domain_account

  async def check_while_kelso_puts_the_route(name, password):
    add_mealie(gateway)
    return await check(name, password)

  gateway.store.check_domain_account = check_while_kelso_puts_the_route
  sent = post_password(visitor, forward_auth(visitor, MEALIE_HOST), PASSWORD)

  assert sent.status_code == 303
  assert sent.headers["location"].startswith(f"https://{MEALIE_HOST}/.kelso/callback?")


def test_a_route_paused_during_the_password_check_leads_nowhere(gateway, visitor):
  setup_mealie(gateway)
  check = gateway.store.check_domain_account

  async def turn_off(name, password):
    found = await check(name, password)
    gateway.store.set_paused("net.klso.mealie", MEALIE_HOST, True)
    return found

  gateway.store.check_domain_account = turn_off
  sent = post_password(visitor, forward_auth(visitor, MEALIE_HOST), PASSWORD)

  assert (
    sent.status_code == 403
    and "Access denied." in sent.text
    and "location" not in sent.headers
  )


def test_cookies_sent_on_several_lines_are_all_read(gateway, visitor):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  response = visitor.get(
    "http://main:8000/forward-auth",
    headers=[
      ("x-forwarded-host", MEALIE_HOST),
      ("x-forwarded-uri", "/"),
      ("kelso-gw-origin", "lan"),
      ("cookie", "app=1"),
      ("cookie", f"__Host-kelso_gw_host={token}"),
    ],
  )
  assert response.status_code == 200
  assert response.headers["cookie"] == "app=1"


def test_api_request_gets_401(gateway, visitor):
  setup_mealie(gateway)
  response = forward_auth(visitor, MEALIE_HOST, accept="application/json")
  assert response.status_code == 401


def test_forward_auth_only_on_main(gateway, visitor):
  setup_mealie(gateway)
  assert visitor.get(f"{AUTH}/forward-auth").status_code == 404


def test_origin_check(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = post_password(visitor, start, PASSWORD, origin="https://evil.example.com")
  assert sent.status_code == 403
  forms = [
    r.path for r in gateway.visitor.routes if "POST" in getattr(r, "methods", ())
  ]
  assert len(forms) == 7
  for path in forms:
    url = AUTH + re.sub(r"\{[^}]+\}", "1", path)
    for origin in ("https://evil.example.com", None):
      headers = {"origin": origin} if origin else {}
      assert visitor.post(url, headers=headers).status_code == 403, (path, origin)


def test_deleting_route_ends_sign_ins(gateway, visitor, api):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  assert api.delete("/api/routes/mealie.example.com").status_code == 200
  assert gateway.store.q("SELECT * FROM host_links") == []
  assert len([g for g in gateway.store.grants() if g["account"]]) == 1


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
      "X-Forwarded-User": payload["app_account"],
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

  ret = f"https://{MEALIE_HOST}/login?redirect=%2Frecipes"
  start = forward_auth(visitor, MEALIE_HOST)
  sent = visitor.post(
    f"{AUTH}/domain-sign-in",
    data=asked(start) | {"return": ret, "username": "kitchen", "password": PASSWORD},
    headers={"origin": AUTH},
  )
  cb2 = visitor.get(sent.headers["location"], headers={"cookie": state_cookie(start)})
  assert cb2.headers["location"] == ret


def test_a_sign_in_is_finished_only_by_the_browser_that_started_it(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = post_password(visitor, start, PASSWORD)

  other = forward_auth(visitor, MEALIE_HOST)
  for cookie in ("", state_cookie(other)):
    refused = visitor.get(sent.headers["location"], headers={"cookie": cookie})
    assert refused.headers["location"].startswith(f"{AUTH}/sign-in?")
    assert "__Host-kelso_gw_host" not in refused.cookies
    sent = post_password(visitor, start, PASSWORD)
  # A forged empty-state digest cannot match a browser with no state cookie.
  forged = visitor.post(
    f"{AUTH}/domain-sign-in",
    data=asked(start)
    | {"state": db.digest(""), "username": "kitchen", "password": PASSWORD},
    headers={"origin": AUTH},
  )
  refused = visitor.get(forged.headers["location"])
  assert refused.headers["location"].startswith(f"{AUTH}/sign-in?")
  assert "__Host-kelso_gw_host" not in refused.cookies

  again = forward_auth(visitor, MEALIE_HOST, state_cookie(start))
  assert asked(again)["state"] == asked(start)["state"]


def test_an_app_that_cannot_be_asked_is_not_linked(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = post_password(visitor, start, PASSWORD)

  def down(method, path, payload=None, timeout=5):
    raise OSError("no kelsod")

  gateway.kelsod._transport = down
  failed = visitor.get(
    sent.headers["location"], headers={"cookie": state_cookie(start)}
  )
  assert failed.status_code == 502 and "Could not sign you in." in failed.text
  assert "no kelsod" not in failed.text
  [row, *_] = gateway.metrics.auth_log()
  assert row["outcome"] == "error" and "no kelsod" in row["reason"]
  assert gateway.store.q("SELECT * FROM host_links") == []


def test_pages_are_not_framed_or_kept(gateway, visitor):
  page = check_page(visitor, f"{AUTH}/")
  assert page.headers["x-frame-options"] == "DENY"
  assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
  assert page.headers["cache-control"] == "no-store"


def test_uppercase_host_with_port_and_clean_throttle(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, "MEALIE.EXAMPLE.COM:443")
  assert start.status_code == 302
  sent = post_password(visitor, start, PASSWORD)
  assert sent.status_code == 303
  callback = visitor.get(
    sent.headers["location"], headers={"cookie": state_cookie(start)}
  )
  token = callback.cookies["__Host-kelso_gw_host"]
  allowed = forward_auth(
    visitor, "MEALIE.EXAMPLE.COM:443", f"__Host-kelso_gw_host={token}"
  )
  assert allowed.status_code == 200
  assert not any(count for count, _ in gateway.throttle.bins[limits.Kind.PASSWORD])


def test_a_paused_app_refuses_access_and_keeps_its_auth(gateway, visitor):
  setup_mealie(gateway)
  gateway.store.set_paused("net.klso.mealie", "mealie.example.com", True)
  for path in ("/", "/recipes", "/.kelso/open"):
    paused = visitor.get(f"https://{MEALIE_HOST}{path}")
    assert paused.status_code == 403 and "Access denied." in paused.text
    closed = visitor.get(f"https://{MEALIE_HOST}{path}", headers=INTERNET)
    assert closed.status_code == 403 and "Access denied." in closed.text
  assert visitor.get(f"{AUTH}/").status_code == 200

  gateway.store.set_paused("net.klso.mealie", "mealie.example.com", False)
  assert (
    gateway.store.route_settings("net.klso.mealie", "mealie.example.com") == db.Access()
  )
  assert visitor.get(f"https://{MEALIE_HOST}/.kelso/open").status_code == 302


def setup_open_mealie(gw):
  uid = setup_mealie(gw)
  sign_in = MEALIE_SIGN_IN | {
    "open_paths": ["/api/", "/.well-known"],
    "login_paths": ["/auth/login"],
  }
  gw.store.put_route(
    "mealie.example.com",
    "net.klso.mealie",
    "example.com",
    "127.0.0.1",
    41003,
    "http",
    sign_in,
    "kelso",
  )
  set_network(gw.policy, "net.klso.mealie", MEALIE_HOST, scope="lan", grant="api")
  return uid


def ask_for(client, uri, cookie="", host=MEALIE_HOST, **sent):
  headers = {"x-forwarded-host": host, "x-forwarded-uri": uri} | sent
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
    "/api/photo%20%281%29.jpg",
    "/API/Recipes",
    "/.well-known/x",
    "/auth/login",
    "/Auth/Login/quick?x=1",
  ],
)
def test_an_open_path_passes_without_sign_in(gateway, visitor, uri):
  setup_open_mealie(gateway)
  response = ask_for(visitor, uri, "__Host-kelso_gw_state=s; app=1")

  assert response.status_code == 200
  assert response.headers["cookie"] == ""
  assert "x-forwarded-user" not in response.headers
  assert "x-mealie-reverse-proxy-secret" not in response.headers


@pytest.mark.parametrize("uri", ["/apiary", "/", "api/x", "", "/auth/loginx"])
def test_a_path_that_only_looks_open_needs_sign_in(gateway, visitor, uri):
  setup_open_mealie(gateway)
  assert ask_for(visitor, uri).status_code == 401


@pytest.mark.parametrize(
  "uri, unclear",
  [
    ("//api/x", True),
    ("/api//x", True),
    ("/api/../admin", True),
    ("/api/./x", True),
    ("/api/..", True),
    ("/api/%2e%2e/admin", True),
    ("/api%2F..%2Fadmin", True),
    ("/api/%252e%252e/admin", True),
    ("/api/..%5cadmin", True),
    ("/api\\..\\admin", True),
    ("/api/..;/admin", True),
    ("/api/x%00", True),
    ("/api/x%7f", True),
    ("/api/\x0b/x", True),
    ("/api/x\x7f", True),
    ("/api/%c0%ae%c0%ae/admin", True),
    ("/api/%C3", True),
    ("/api/%ff", True),
    ("/api/logi%6E", True),
    ("/api/logi%6e", True),
    ("/api/%41", True),
    ("/api/%35", True),
    ("/api/a%2Db", True),
    ("/api/a%5Fb", True),
    ("/api/%7Ex", True),
    ("/api/x%", True),
    ("/api/x%4", True),
    ("/api/x%zz", True),
    ("/api/photo%20%281%29.jpg", False),
    ("/api/a%2Cb", False),
    ("/api/caf%C3%A9", False),
    ("/api/x?next=/../admin%6E", False),
  ],
)
def test_a_path_an_app_might_read_differently_is_unclear(uri, unclear):
  assert apps.unclear(uri) is unclear


def test_an_unclear_path_is_refused_whoever_asks(gateway, visitor):
  setup_open_mealie(gateway)
  token, _ = sign_in(visitor)
  for cookie in ("", f"__Host-kelso_gw_host={token}"):
    refused = ask_for(visitor, "/api/logi%6E", cookie)
    assert refused.status_code == 400 and refused.content == b""
  page = ask_for(visitor, "/api/../admin", accept="text/html")
  assert page.status_code == 400 and "Invalid address." in page.text
  set_network(
    gateway.policy, "net.klso.mealie", "mealie.example.com", scope="lan", grant="pass"
  )
  assert ask_for(visitor, "/x/../admin").status_code == 400


def test_a_login_path_refuses_an_address_over_the_limit_with_no_body(gateway, visitor):
  setup_open_mealie(gateway)
  for _ in range(3):
    assert ask_for(visitor, "/auth/login").status_code == 200
  refused = ask_for(visitor, "/auth/login")

  assert refused.status_code == 429
  assert refused.content == b""
  assert 0 < int(refused.headers["retry-after"]) <= 60
  browser = ask_for(visitor, "/auth/login", accept="text/html")
  assert browser.status_code == 429 and "Too many attempts" in browser.text
  assert ask_for(visitor, "/api/x").status_code == 200
  other = {"x-forwarded-for": "10.0.0.10"}
  assert ask_for(visitor, "/auth/login", **other).status_code == 200
  token, _ = sign_in(visitor)
  signed_in = ask_for(visitor, "/auth/login", f"__Host-kelso_gw_host={token}")
  assert signed_in.status_code == 200


@pytest.mark.parametrize(
  "address, key",
  [
    ("203.0.113.7", "203.0.113.7"),
    ("::ffff:203.0.113.7", "203.0.113.7"),
    ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
    ("2001:db8:1:2::9", "2001:db8:1:2::/64"),
    ("fe80::1%eth0", "fe80::/64"),
    ("testclient", "testclient"),
  ],
)
def test_an_ipv6_visitor_is_limited_by_its_64(address, key):
  assert limits.address_key(address) == key


@pytest.mark.parametrize(
  "origin, key", [("lan", "lan 192.168.1.20"), (None, "internet 192.168.1.20")]
)
def test_a_relayed_visitor_never_shares_a_lan_visitors_bin(origin, key):
  headers = sent_from("192.168.1.20")
  headers[web.frontend.ORIGIN_HEADER] = origin
  scope = {
    "type": "http",
    "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items() if v],
    "client": ("172.17.0.1", 1),
  }
  assert web.throttle_key(Request(scope)) == key


def test_a_bin_counts_one_kind_for_one_window_and_each_throttle_has_its_salt(
  monkeypatch,
):
  now = [1000.0]
  monkeypatch.setattr(limits.time, "monotonic", lambda: now[0])
  throttle = limits.Throttle()
  throttle.limits = dict.fromkeys(limits.Kind, 2)
  login, address = limits.Kind.LOGIN, "203.0.113.7"
  assert throttle.count(login, address) == throttle.count(login, address) == 0
  assert throttle.count(limits.Kind.PASSWORD, address) == 0
  now[0] += limits.WINDOW - 1
  assert throttle.count(login, address) == 1
  now[0] += 1
  assert throttle.count(login, address) == 0
  assert sum(count for count, _ in throttle.bins[login]) == 1
  other = limits.Throttle()
  assert other.salt != throttle.salt


def test_an_app_with_its_sign_in_off_still_counts_its_logins(gateway, visitor):
  sign_in = {"kind": None, "login_paths": ["/users/login"]}
  gateway.store.put_route(
    "wiki.example.com",
    "net.klso.wiki",
    "example.com",
    "10.0.0.5",
    41004,
    "http",
    sign_in,
    "kelso",
  )
  set_network(
    gateway.policy,
    "net.klso.wiki",
    WIKI_HOST,
    scope="internet",
    grant="pass",
  )
  set_network(gateway.policy, "net.klso.wiki", WIKI_HOST, scope="lan", grant="pass")

  for uri in ("/Users/Login", "/users/login", "/users/login/x"):
    answer = ask_for(visitor, uri, host=WIKI_HOST, **INTERNET)
    assert answer.status_code == 200 and not answer.headers.get("cookie")
    # The frontend counts it toward a lockdown whatever the app answers.
    assert answer.headers["kelso-gw-count"] == "1"
  refused = ask_for(visitor, "/USERS/LOGIN", host=WIKI_HOST, **INTERNET)
  assert refused.status_code == 429 and "kelso-gw-count" not in refused.headers
  assert ask_for(visitor, "/photos", host=WIKI_HOST).status_code == 200
  assert "kelso-gw-count" not in ask_for(visitor, "/photos", host=WIKI_HOST).headers


@pytest.mark.parametrize(
  "uri, kind",
  [
    ("/api/login", apps.PathKind.LOGIN),
    ("/API/Login/x", apps.PathKind.LOGIN),
    ("/api/login%20", apps.PathKind.OPEN),
    ("/Api/Caf%C3%A9", apps.PathKind.OPEN),
    ("/apix", apps.PathKind.SIGN_IN),
    ("/other?/api", apps.PathKind.SIGN_IN),
  ],
)
def test_a_path_is_matched_in_lower_case(uri, kind):
  sign_in = apps.SignIn(open_paths=["/api"], login_paths=["/api/login"])
  assert sign_in.path_kind(uri) is kind


def test_a_signed_in_browser_keeps_its_sign_in_on_an_open_path(gateway, visitor):
  setup_open_mealie(gateway)
  token, _ = sign_in(visitor)
  cookie = f"__Host-kelso_gw_host={token}; app=1"
  response = ask_for(visitor, "/api/recipes", cookie)

  assert response.headers["x-forwarded-user"] == "family"
  assert response.headers["cookie"] == "app=1"


@pytest.mark.parametrize(
  "key, shown",
  [("open_paths", "1 public endpoint"), ("login_paths", "1 sign-in endpoint")],
)
def test_a_route_puts_only_plain_open_paths(gateway, api, admin, key, shown):
  payload = {
    "app": "net.klso.mealie",
    "domain": "example.com",
    "address": "127.0.0.1",
    "port": 41003,
    "sign_in": MEALIE_SIGN_IN | {key: ["/api/"]},
  }
  unplain = (["/a/*"], ["/*/a"], ["/a/**/b"], ["/a/x*/b"])
  for bad in (["/"], ["/api/../x"], ["/a%2e"], ["/Api"], ["/a+b"], *unplain):
    sign_in = MEALIE_SIGN_IN | {key: bad}
    refused = api.put(
      "/api/routes/mealie.example.com", json=payload | {"sign_in": sign_in}
    )
    assert refused.status_code == 400 and key in refused.json()["error"]
  for bad in ("/api/", [1], None):
    sign_in = MEALIE_SIGN_IN | {key: bad}
    refused = api.put(
      "/api/routes/mealie.example.com", json=payload | {"sign_in": sign_in}
    )
    assert refused.status_code == 422
  assert api.put("/api/routes/mealie.example.com", json=payload).status_code == 200
  assert getattr(
    gateway.routes.by_host(MEALIE_HOST).routes[MEALIE_HOST].sign_in, key
  ) == ("/api",)

  assert shown in admin.get(f"/admin/apps/{MEALIE_HOST}").text
  set_network(
    gateway.policy, "net.klso.mealie", "mealie.example.com", scope="lan", grant="pass"
  )
  assert shown in admin.get(f"/admin/apps/{MEALIE_HOST}").text


def test_an_app_that_signs_in_as_no_account_leaves_its_open_paths_open(
  gateway, visitor
):
  sign_in = {"kind": None, "header_names": [], "open_paths": ["/api/"]}
  gateway.store.put_route(
    "wiki.example.com",
    "net.klso.wiki",
    "example.com",
    "10.0.0.5",
    41004,
    "http",
    sign_in,
    "kelso",
  )
  set_network(gateway.policy, "net.klso.wiki", WIKI_HOST, scope="lan", grant="api")
  ask = {"x-forwarded-host": WIKI_HOST, "accept": "application/json"}

  def status(uri):
    headers = ask | {"x-forwarded-uri": uri}
    return visitor.get("http://main:8000/forward-auth", headers=headers).status_code

  assert status("/api/x") == 200
  assert status("/photos") == 401


def _request(headers):
  raw = [(k.encode(), v.encode()) for k, v in headers]
  return Request({"type": "http", "headers": raw, "client": ("172.18.0.3", 5000)})


@pytest.mark.parametrize(
  "headers, lan",
  [
    ([("kelso-gw-origin", "lan")], True),
    ([("kelso-gw-origin", "internet")], False),
    ([("kelso-gw-origin", "LAN")], False),
    ([("x-forwarded-for", LAN)], False),
    ([], False),
  ],
)
def test_a_request_is_from_the_lan_only_when_the_frontend_says_so(headers, lan):
  assert web.from_lan(_request(headers)) is lan


def test_an_app_off_the_internet_is_refused_there_before_any_sign_in(gateway, visitor):
  uid = setup_open_mealie(gateway)
  gateway.policy.delete(
    gateway.store.grant_like("net.klso.mealie", MEALIE_HOST, uid, "any")["id"]
  )
  grant_account(
    gateway.policy, "net.klso.mealie", MEALIE_HOST, uid, "family", scope="lan"
  )
  add_wiki(gateway, auth=False)

  page = ask_for(visitor, "/recipes", accept="text/html", **INTERNET)
  assert page.status_code == 403 and "Access denied." in page.text
  api = ask_for(visitor, "/api/x", **INTERNET)
  assert api.status_code == 403 and api.content == b""
  assert ask_for(visitor, "/auth/login", **INTERNET).status_code == 403
  assert ask_for(visitor, "/", host=WIKI_HOST, **INTERNET).status_code == 403
  # No origin header: the internet.
  unsaid = TestClient(gateway.visitor, headers={"x-forwarded-for": LAN})
  assert ask_for(unsaid, "/", host=WIKI_HOST).status_code == 403
  assert ask_for(visitor, "/", host=WIKI_HOST).status_code == 200
  assert ask_for(visitor, "/api/x").status_code == 200

  start = forward_auth(visitor, MEALIE_HOST)
  query = {"app": "net.klso.mealie", "return": f"https://{MEALIE_HOST}/"}
  for app in (query["app"], "missing"):
    page = visitor.get(f"{AUTH}/sign-in", params=query | {"app": app}, headers=INTERNET)
    sent = visitor.post(
      f"{AUTH}/domain-sign-in",
      data=asked(start) | {"app": app, "username": "kitchen", "password": PASSWORD},
      headers={"origin": AUTH} | INTERNET,
    )
    for response in (page, sent):
      assert response.status_code == 400
      assert "This sign-in link is not valid." in response.text
      assert "mealie" not in response.text


@pytest.mark.parametrize(
  "internet_open, open_path, login_path",
  [(False, 401, 401), (True, 200, 200)],
)
def test_the_internet_gets_open_and_login_paths_only_when_the_operator_says(
  gateway, visitor, internet_open, open_path, login_path
):
  setup_open_mealie(gateway)

  if internet_open:
    set_network(
      gateway.policy,
      "net.klso.mealie",
      MEALIE_HOST,
      scope="internet",
      grant="api",
    )
  discovery = ask_for(visitor, "/api/x", **INTERNET)
  assert discovery.status_code == open_path
  assert "kelso-gw-login" not in discovery.headers
  login = ask_for(visitor, "/auth/login", **INTERNET)
  assert login.status_code == login_path
  assert forward_auth(visitor, MEALIE_HOST).status_code == 302
  token, _ = sign_in(visitor)
  cookie = f"__Host-kelso_gw_host={token}"
  assert ask_for(visitor, "/recipes", cookie, **INTERNET).status_code == 200


CHECK = {
  "path": "/users/me",
  "headers": ["Authorization", "X-Token"],
  "query": ["api_key"],
}
UPSTREAM = "http://host.docker.internal:41003"


def put_checked_mealie(gw, asks=CHECK):
  gw.store.put_route(
    "mealie.example.com",
    "net.klso.mealie",
    "example.com",
    "127.0.0.1",
    41003,
    "http",
    MEALIE_SIGN_IN | {"check": asks},
    "kelso",
  )


def setup_checked_mealie(gw):
  setup_mealie(gw)
  put_checked_mealie(gw)
  set_network(gw.policy, "net.klso.mealie", MEALIE_HOST, scope="lan", grant="api")
  asked = []

  def probe(upstream, host, path, tokens):
    asked.append((upstream, host, path, tokens))
    said = {t.value for t in tokens}
    if "down" in said:
      raise OSError("connection refused")
    if "broken" in said:
      return 500
    return 204 if said & {"good", "go od"} else 401

  gw.checks._probe = probe
  return asked


@pytest.mark.parametrize(
  "uri, sent, tokens, status",
  [
    ("/items", {"x-token": "good"}, [("header", "X-Token", "good")], 200),
    (
      "/items?api_key=other&API_KEY=x",
      {"authorization": "Client=tv", "x-token": "good"},
      [
        ("header", "Authorization", "Client=tv"),
        ("header", "X-Token", "good"),
        ("query", "api_key", "other"),
      ],
      200,
    ),
    (
      "/socket?api_key=go%20od&api_key=second",
      {},
      [("query", "api_key", "go od")],
      200,
    ),
    ("/items", {"x-token": "stolen"}, [("header", "X-Token", "stolen")], 401),
    ("/items", {"x-token": "broken"}, [("header", "X-Token", "broken")], 502),
    ("/items", {"x-token": "down"}, [("header", "X-Token", "down")], 502),
  ],
)
def test_a_token_is_checked_with_the_app_once(
  gateway, visitor, uri, sent, tokens, status
):
  asked = setup_checked_mealie(gateway)
  cookie = "__Host-kelso_gw_state=s; app=1"

  first = ask_for(visitor, uri, cookie, **sent)
  again = ask_for(visitor, uri, cookie, **sent)

  assert first.status_code == again.status_code == status
  assert asked[0] == (UPSTREAM, MEALIE_HOST, "/users/me", tuple(tokens))
  assert len(asked) == (2 if status == 502 else 1)
  if status == 200:
    assert first.headers["cookie"] == ""
    assert "x-forwarded-user" not in first.headers


def test_a_header_with_its_fields_in_another_order_is_the_same_token(gateway, visitor):
  asked = setup_checked_mealie(gateway)
  one = 'MediaBrowser Client="tv", Token="good", Device="a, b"'
  other = 'MediaBrowser Token="good", Device="a, b",Client="tv"'
  changed = 'MediaBrowser Client="tv", Device="a, b", Token="stolen"'

  def probe(*asking):
    asked.append(asking)
    return 204 if 'Token="good"' in asking[3][0].value else 401

  gateway.checks._probe = probe

  assert ask_for(visitor, "/items", authorization=one).status_code == 200
  assert ask_for(visitor, "/items", authorization=other).status_code == 200
  assert ask_for(visitor, "/items", authorization=changed).status_code == 401
  assert [probe[3][0].value for probe in asked] == [one, changed]


def test_a_request_with_no_token_is_not_checked(gateway, visitor):
  asked = setup_checked_mealie(gateway)

  assert ask_for(visitor, "/items?other=1", **{"x-other": "good"}).status_code == 401
  assert asked == []


def test_an_answer_is_for_one_check_path(gateway, visitor):
  asked = setup_checked_mealie(gateway)
  good = {"x-token": "good"}
  assert ask_for(visitor, "/items", **good).status_code == 200

  put_checked_mealie(gateway, CHECK | {"path": "/admins/me"})
  gateway.checks._probe = lambda *probe: asked.append(probe) or 401

  assert ask_for(visitor, "/items", **good).status_code == 401
  assert [probe[2] for probe in asked] == ["/users/me", "/admins/me"]


def test_a_token_is_checked_wherever_the_app_is_served(gateway, visitor, admin):
  asked = setup_checked_mealie(gateway)
  good = {"x-token": "good"}
  uid = gateway.store.domain_accounts()[0]["id"]
  gateway.policy.delete(
    gateway.store.grant_like("net.klso.mealie", MEALIE_HOST, uid, "any")["id"]
  )
  grant_account(
    gateway.policy, "net.klso.mealie", MEALIE_HOST, uid, "family", scope="lan"
  )

  assert ask_for(visitor, "/items", **INTERNET, **good).status_code == 403
  assert asked == []

  page = admin.get(f"/admin/apps/{MEALIE_HOST}").text
  assert "the app's own tokens" in page.replace("&#39;", "'") and "/users/me" in page
  grant_account(
    gateway.policy, "net.klso.mealie", MEALIE_HOST, uid, "family", scope="any"
  )
  assert ask_for(visitor, "/items", **INTERNET, **good).status_code == 401
  set_network(
    gateway.policy,
    "net.klso.mealie",
    MEALIE_HOST,
    scope="internet",
    grant="api",
  )

  assert ask_for(visitor, "/items", **INTERNET, **good).status_code == 200
  for n in range(6):
    assert ask_for(visitor, f"/items?api_key=mine{n}", **good).status_code == 200
  for n in range(3):
    assert ask_for(visitor, "/items", **{"x-token": f"guess{n}"}).status_code == 401
  assert ask_for(visitor, "/items", **good).status_code == 200
  assert len(asked) == 10


def test_only_a_refused_token_counts_toward_the_limit(gateway, visitor):
  setup_checked_mealie(gateway)
  set_network(
    gateway.policy,
    "net.klso.mealie",
    MEALIE_HOST,
    scope="lan",
    grant="api",
  )
  assert ask_for(visitor, "/items", **{"x-token": "good"}).status_code == 200
  for n in range(3):
    assert ask_for(visitor, "/items", **{"x-token": f"guess{n}"}).status_code == 401
  refused = ask_for(visitor, "/items", **{"x-token": "guess3"})
  assert refused.status_code == 429 and refused.headers["retry-after"]
  # A client the app has vouched for goes on. No new token is tried.
  assert ask_for(visitor, "/items", **{"x-token": "good"}).status_code == 200


def test_a_login_path_is_marked_for_the_frontend(gateway, visitor):
  setup_open_mealie(gateway)
  assert ask_for(visitor, "/auth/login").headers["kelso-gw-login"] == "1"
  assert "kelso-gw-login" not in ask_for(visitor, "/api/x").headers


def test_checks_at_once_share_one_question_and_few_run_together(gateway):
  running = []
  most = []

  def probe(*asked):
    running.append(asked)
    most.append(len(running))
    time.sleep(0.02)
    running.remove(asked)
    return 204

  gateway.checks._probe = probe

  async def many():
    def ask(*asked):
      return gateway.checks.ask(*asked, wait=lambda: 0, fail=None)

    same = [ask("http://a:1", "h", "/me", ()) for _ in "abc"]
    others = [ask("http://a:1", f"h{n}", "/me", ()) for n in range(8)]
    return await asyncio.gather(*same, *others)

  assert asyncio.run(many()) == [True] * 11
  assert len(most) == 9 and max(most) == check.AT_ONCE


def test_each_route_of_an_app_has_its_own_sign_in(gateway, visitor):
  setup_open_mealie(gateway)
  gateway.store.put_route(
    "mealie-admin.example.com",
    "net.klso.mealie",
    "example.com",
    "127.0.0.1",
    41009,
    "http",
    {"kind": "header", "header_names": ["X-User"], "open_paths": ["/health"]},
    "kelso",
    name="admin",
  )
  app = gateway.routes.by_host(MEALIE_HOST)
  admin_host = "mealie-admin.example.com"
  set_network(
    gateway.policy,
    "net.klso.mealie",
    admin_host,
    scope="lan",
    grant="api",
  )

  assert ask_for(visitor, "/api/x").status_code == 200
  assert ask_for(visitor, "/health").status_code == 401
  assert ask_for(visitor, "/health", host=admin_host).status_code == 200
  assert ask_for(visitor, "/api/x", host=admin_host).status_code == 401
  assert app.routes[admin_host].name == "admin"
  assert app.routes[admin_host].sign_in.open_paths == ("/health",)
  assert app.routes[admin_host].sign_in.header_names == ("X-User",)
  assert app.routes[MEALIE_HOST].sign_in.header_names == (
    "X-Forwarded-User",
    "X-Mealie-Reverse-Proxy-Secret",
  )


def test_a_probe_sends_the_tokens_under_the_routes_own_host():
  seen = []

  class App(BaseHTTPRequestHandler):
    def do_GET(self):
      seen.append((self.path, dict(self.headers)))
      self.send_response(204)
      self.end_headers()

    def log_message(self, *args):
      pass

  server = HTTPServer(("127.0.0.1", 0), App)
  threading.Thread(target=server.handle_request, daemon=True).start()
  tokens = (
    check.Token("header", "X-Token", "t"),
    check.Token("query", "api_key", "a b"),
  )

  upstream = f"http://127.0.0.1:{server.server_port}"
  status = check._probe(upstream, "tv.example.com", "/users/me", tokens)
  server.server_close()

  assert status == 204
  [(path, headers)] = seen
  assert path == "/users/me?api_key=a+b"
  assert headers == {
    "Host": "tv.example.com",
    "X-Token": "t",
    "Accept-Encoding": "identity",
  }


@pytest.mark.parametrize(
  "uri, kind",
  [
    ("/items/abc/images", apps.PathKind.OPEN),
    ("/Items/abc/Images/Primary/0?tag=x", apps.PathKind.OPEN),
    ("/items/abc/imagesets", apps.PathKind.SIGN_IN),
    ("/items/abc", apps.PathKind.SIGN_IN),
    ("/items/images", apps.PathKind.SIGN_IN),
    ("/items//images", apps.PathKind.SIGN_IN),
    ("/items/abc/def/images", apps.PathKind.SIGN_IN),
    ("/itemsx/abc/images", apps.PathKind.SIGN_IN),
    ("/users/abc/login", apps.PathKind.LOGIN),
    ("/images/1/user/2/count/x", apps.PathKind.OPEN),
    ("/images/1/user//count", apps.PathKind.SIGN_IN),
    ("/images/1/user/2", apps.PathKind.SIGN_IN),
    ("/images/1/users/2/count", apps.PathKind.SIGN_IN),
  ],
)
def test_a_star_in_a_path_is_one_whole_segment(uri, kind):
  sign_in = apps.SignIn(
    open_paths=("/items/*/images", "/images/*/user/*/count"),
    login_paths=("/users/*/login",),
  )
  assert sign_in.path_kind(uri) is kind


def test_status_shows_a_client_an_app_vouched_for(gateway, visitor, admin):
  setup_checked_mealie(gateway)
  assert "mealie session" not in admin.get("/admin/status").text
  sent = {"x-token": "good", "x-forwarded-for": "10.0.0.7"}
  for agent in ("Swiftfin/2 CFNetwork/3860", "libmpv", "Swiftfin/2 CFNetwork/3860"):
    assert (
      ask_for(visitor, "/items", **sent, **{"user-agent": agent}).status_code == 200
    )
  assert ask_for(visitor, "/items", **{"x-token": "bad"}).status_code == 401

  (client,) = gateway.checks.clients()
  assert (client.address, client.agents) == ("10.0.0.7", ["Swiftfin/2", "libmpv"])
  page = admin.get("/admin/status").text
  assert "mealie session" in page and "10.0.0.7" in page
  assert "Swiftfin/2, libmpv" in page


def test_a_burst_of_refused_tokens_stops_at_the_limit_whoever_hangs_up(gateway):
  probed = []
  failed = []

  def probe(*asked):
    probed.append(asked)
    time.sleep(0.01)
    return 401

  gateway.checks._probe = probe

  async def burst():
    def ask(n):
      return gateway.checks.ask(
        "http://a:1",
        f"h{n}",
        "/me",
        (),
        wait=lambda: 7 if len(failed) >= 6 else 0,
        fail=lambda: failed.append(n),
      )

    asks = [asyncio.ensure_future(ask(n)) for n in range(20)]
    await asyncio.sleep(0)
    # A client that hangs up before its answer still counts.
    asks[0].cancel()
    return await asyncio.gather(*asks, return_exceptions=True)

  answers = asyncio.run(burst())
  assert isinstance(answers[0], asyncio.CancelledError) and 0 in failed
  assert len(failed) == len(probed) < 6 + check.AT_ONCE
  assert sum(isinstance(a, check.TooMany) for a in answers) == 20 - len(probed)


def test_only_so_many_questions_wait_for_a_probe(gateway):
  gateway.checks._probe = lambda *asked: time.sleep(0.01) or 204

  async def flood():
    def ask(n):
      return gateway.checks.ask(
        "http://a:1", f"h{n}", "/me", (), wait=lambda: 0, fail=None
      )

    return await asyncio.gather(
      *(ask(n) for n in range(check.WAITING + 5)), return_exceptions=True
    )

  answers = asyncio.run(flood())
  assert answers.count(True) == check.WAITING
  assert sum(isinstance(a, check.Busy) for a in answers) == 5


def test_a_token_too_long_to_be_one_is_not_asked_about(gateway, visitor):
  asked = setup_checked_mealie(gateway)
  long = "good " + "x" * check.LONGEST

  assert ask_for(visitor, "/items", **{"x-token": long}).status_code == 401
  assert asked == []


def test_a_lockdown_lasts_its_minutes_unless_lifted(monkeypatch, caplog):
  now = [1000.0]
  monkeypatch.setattr(limits.time, "monotonic", lambda: now[0])
  lockdowns = limits.Lockdowns(lambda: {"lockdown_minutes": 5})
  almost = limits.LOCKDOWN_AT - 1
  assert not lockdowns.count("a", almost)
  now[0] += limits.LOCKDOWN_WINDOW
  assert not lockdowns.count("a", almost)
  assert lockdowns.locked() == {}
  assert lockdowns.count("a", 1) and not lockdowns.count("a", almost + 1)
  assert lockdowns.locked() == {"a": 300}
  now[0] += 299
  assert lockdowns.left("a") == 1 and lockdowns.left("b") == 0
  now[0] += 1
  assert lockdowns.locked() == {}
  assert lockdowns.count("a", almost + 1)
  caplog.set_level("INFO", logger="kelso.gw")
  lockdowns.lift("a")
  lockdowns.lift("b")
  assert lockdowns.left("a") == 0
  assert caplog.text.count("lifted") == 1


def test_an_app_locked_down_stays_closed_to_the_internet_until_lifted(
  gateway, visitor, admin, fake_frontend
):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  fake_frontend.denied = {"net.klso.mealie": limits.LOCKDOWN_AT - 1, "sign-in": 1}
  asyncio.run(gateway.sync_frontend())
  assert ask_for(visitor, "/", **INTERNET).status_code == 401
  puts = fake_frontend.calls.count(("PUT", "/config"))
  fake_frontend.denied = {"net.klso.mealie": 1}
  asyncio.run(gateway.sync_frontend())
  # In the same pass, as the app stays open until the frontend hears.
  assert fake_frontend.calls.count(("PUT", "/config")) == puts + 1
  deadline = fake_frontend.config["lockdowns"]["net.klso.mealie"]
  asyncio.run(gateway.push())
  assert fake_frontend.config["lockdowns"]["net.klso.mealie"] == deadline

  locked = post_password(visitor, start, PASSWORD, address="203.0.113.4")
  assert locked.status_code == 429 and "Try again in" in locked.text
  for url in (start.headers["location"], f"https://{MEALIE_HOST}/.kelso/open"):
    page = visitor.get(url, headers=INTERNET)
    assert page.status_code == 429 and "Try again in" in page.text
  metrics = TestClient(gateway.metrics_app).get("/metrics").text
  assert "gw_lockdowns_total 1" in metrics.splitlines()
  assert 'gw_throttled_total{app="mealie"} 3' in metrics.splitlines()
  assert post_password(visitor, start, PASSWORD, address="10.0.0.10").status_code == 303
  page = admin.get("/admin/status").text
  assert "Locked down" in page and "5 more minutes" in page
  access = admin.get(f"/admin/apps/{MEALIE_HOST}").text
  assert "Locked down for 5 more min." in access and "/admin/status#lockdowns" in access

  lift = {"key": "net.klso.mealie"}
  assert admin.post("/admin/lockdowns/lift", data=lift).status_code == 303
  assert fake_frontend.config["lockdowns"] == {}
  assert ask_for(visitor, "/", **INTERNET).status_code == 401
  assert "Locked down" not in admin.get("/admin/status").text


def test_only_what_may_be_a_guess_counts_toward_a_lockdown(gateway, visitor):
  setup_checked_mealie(gateway)
  set_network(
    gateway.policy,
    "net.klso.mealie",
    MEALIE_HOST,
    scope="internet",
    grant="api",
  )
  for sent, status, counts in (
    ({"x-token": "guess"}, 401, "1"),
    ({}, 401, None),
    ({"x-token": "good"}, 200, None),
  ):
    answer = ask_for(visitor, "/items", **sent, **INTERNET)
    assert (answer.status_code, answer.headers.get("kelso-gw-count")) == (
      status,
      counts,
    )


def test_an_app_that_is_down_throttles_no_one(gateway, visitor):
  setup_checked_mealie(gateway)
  set_network(
    gateway.policy,
    "net.klso.mealie",
    MEALIE_HOST,
    scope="internet",
    grant="api",
  )
  for n in range(limits.LIMITS[limits.Kind.LOGIN] + 5):
    sent = {"x-token": "down" if n % 2 else "broken"}
    answer = ask_for(visitor, "/items", **sent, **INTERNET)
    assert answer.status_code == 502 and "kelso-gw-count" not in answer.headers


def test_a_locked_down_app_refuses_forwarded_requests(gateway, visitor):
  setup_mealie(gateway)
  gateway.lockdowns.count("net.klso.mealie", limits.LOCKDOWN_AT)
  refused = ask_for(visitor, "/", **INTERNET)
  assert refused.status_code == 429 and refused.content == b""
  assert refused.headers["kelso-gw-count"] == "0"
  assert int(refused.headers["retry-after"]) == 300


def test_only_a_password_check_takes_its_time(gateway, visitor, monkeypatch):
  waited = []

  async def steady(started):
    waited.append(started)

  monkeypatch.setattr(web, "steady", steady)
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  for _ in range(limits.LIMITS[limits.Kind.PASSWORD] + 3):
    post_password(visitor, start, "wrong")
  assert len(waited) == gateway.throttle.limits[limits.Kind.PASSWORD]


def test_a_check_waiting_its_turn_meets_a_lockdown_reached_meanwhile():
  throttle = limits.Throttle(max_concurrent=1)
  locked = []

  def before():
    if locked:
      raise limits.LockedDown("mealie", 300)

  async def verify():
    locked.append(True)
    return None

  async def both():
    return await asyncio.gather(
      *(
        throttle.check(limits.Kind.PASSWORD, f"203.0.113.{n}", verify, before=before)
        for n in range(2)
      ),
      return_exceptions=True,
    )

  first, second = asyncio.run(both())
  assert first == (0, None) and isinstance(second, limits.LockedDown)


def test_forward_auth_hardening_paused_admin_cookie_trailing_dot_and_fragment(
  gateway, visitor
):
  setup_mealie(gateway)
  token, _ = sign_in(visitor)
  cookie = f"__Host-kelso_gw_host={token}"

  # Admin session cookie is stripped even when present alongside a valid host cookie.
  res = visitor.get(
    "http://main:8000/forward-auth",
    headers={
      "x-forwarded-host": f"{MEALIE_HOST}.",
      "x-forwarded-uri": "/",
      "kelso-gw-origin": "lan",
      "cookie": f"{cookie}; __Host-kelso_gw_admin=topsecret; app=1",
    },
  )
  assert res.status_code == 200
  assert res.headers["cookie"] == "app=1"

  # Paused apps are refused directly in /forward-auth even before the frontend swaps.
  gateway.store.set_paused("net.klso.mealie", "mealie.example.com", True)
  assert (
    forward_auth(visitor, MEALIE_HOST, cookie=cookie, accept="*/*").status_code == 403
  )
  assert forward_auth(visitor, MEALIE_HOST, cookie=cookie).status_code == 403
  gateway.store.set_paused("net.klso.mealie", "mealie.example.com", False)

  # Some apps read /api/login#x as /api/login. Encoded, # and ? are part of a name.
  assert ask_for(visitor, "/api/login#x", cookie=cookie).status_code == 400
  for name in ("/files/C%23%20notes.pdf", "/files/Who%3F.jpg"):
    assert ask_for(visitor, name, cookie=cookie).status_code == 200

  # /settings on a non-auth host returns 404.
  assert (
    visitor.get(f"https://{MEALIE_HOST}/settings", headers=sent_from(LAN)).status_code
    == 404
  )


def _changed_meanwhile(monkeypatch, change, check, *args):
  hashed = db._scrypt

  async def run():
    loop = asyncio.get_running_loop()
    changed = []

    def then_change(value, salt):
      done = hashed(value, salt)
      if not changed:
        changed.append(True)
        asyncio.run_coroutine_threadsafe(change(), loop).result(10)
      return done

    monkeypatch.setattr(db, "_scrypt", then_change)
    return await check(*args)

  return asyncio.run(run())


@pytest.mark.parametrize("change", ["password", "active", "deleted"])
def test_a_domain_account_changed_during_its_check_is_refused(
  gateway, monkeypatch, change
):
  store = gateway.store
  aid = add_account(store, "jo", "Jo", "old password")

  async def meanwhile():
    if change == "password":
      await store.set_password(aid, "new password")
    elif change == "active":
      store.set_active(aid, False)
    else:
      store.delete_domain_account(aid)

  asked = (store.check_domain_account, "jo", "old password")
  assert _changed_meanwhile(monkeypatch, meanwhile, *asked) is None


@pytest.mark.parametrize(
  "headers",
  [{"X-Forwarded-User": "Łukasz"}, {"Cookie": "a=b"}, {"X User": "a"}],
)
def test_a_header_the_gateway_cannot_send_does_not_link(gateway, visitor, headers):
  setup_mealie(gateway)
  gateway.kelsod._transport = lambda *a: {"headers": headers}
  start = forward_auth(visitor, MEALIE_HOST)
  sent = post_password(visitor, start, PASSWORD)
  callback = visitor.get(
    sent.headers["location"], headers={"cookie": state_cookie(start)}
  )
  assert callback.status_code == 502


def test_sibling_routes_enforce_separate_access(gateway, visitor):
  setup_open_mealie(gateway)
  store = gateway.store
  app = "net.klso.mealie"
  kiosk = "kiosk-mealie.example.com"
  store.put_route(
    "kiosk-mealie.example.com",
    app,
    "example.com",
    "127.0.0.1",
    41009,
    "http",
    MEALIE_SIGN_IN | {"login_paths": ["/auth/login"]},
    "kelso",
    "kiosk",
  )
  set_network(gateway.policy, app, kiosk, scope="lan", grant="api")
  set_network(gateway.policy, app, MEALIE_HOST, scope="internet", grant="api")
  assert ask_for(visitor, "/auth/login", host=kiosk, **INTERNET).status_code == 403
  assert ask_for(visitor, "/auth/login", host=kiosk).status_code == 200
  assert forward_auth(visitor, kiosk).status_code == 403
  assert ask_for(visitor, "/auth/login", **INTERNET).status_code == 200
  store.set_paused(app, kiosk, True)
  assert ask_for(visitor, "/auth/login", host=kiosk).status_code == 403
  assert ask_for(visitor, "/auth/login").status_code == 200


def test_grant_revoked_during_token_check_applies_to_next_request(gateway, visitor):
  setup_checked_mealie(gateway)

  async def revoke(*args, **kwargs):
    set_network(gateway.policy, "net.klso.mealie", MEALIE_HOST, scope="lan", grant=None)
    return True

  gateway.checks.ask = revoke
  result = ask_for(visitor, "/items", **{"x-token": "good"})
  assert result.status_code == 200 and "kelso-gw-count" not in result.headers
  assert ask_for(visitor, "/items", **{"x-token": "good"}).status_code == 401


def test_private_jellyfin_login_requires_a_grant(gateway, visitor):
  app, host = "net.klso.jellyfin", "jelly.example.com"
  path = "/Users/AuthenticateByName"
  store = gateway.store
  store.put_route(
    host,
    app,
    "example.com",
    "127.0.0.1",
    41010,
    "http",
    {"login_paths": [path.lower()]},
    "kelso",
  )
  aid = add_account(store, "john", "John", PASSWORD)
  grant_account(gateway.policy, app, host, aid, scope="internet")
  assert ask_for(visitor, path, host=host, accept="text/html").status_code == 403
  assert ask_for(visitor, path, host=host, **INTERNET).status_code == 401
  assert (
    ask_for(visitor, path, host=host, accept="text/html", **INTERNET).status_code == 302
  )
  set_network(gateway.policy, app, host, scope="internet", grant="api")
  assert ask_for(visitor, path, host=host, **INTERNET).status_code == 200


def test_paused_hostname_refuses_the_form_and_password_before_hashing(gateway, visitor):
  setup_mealie(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  gateway.store.set_paused("net.klso.mealie", MEALIE_HOST, True)
  gateway.store.check_domain_account = lambda *args: pytest.fail("password checked")
  for refused in (
    visitor.get(start.headers["location"]),
    post_password(visitor, start, PASSWORD),
  ):
    assert refused.status_code == 403 and "Access denied." in refused.text


def test_lockdown_during_password_check_refuses_the_return(gateway, visitor):
  uid = setup_mealie(gateway)
  otp = pyotp.TOTP(pyotp.random_base32())
  gateway.store.set_totp(uid, otp.secret, 0)
  app = "net.klso.mealie"
  check = gateway.store.check_domain_account

  async def during(name, password):
    account = await check(name, password)
    gateway.lockdowns.count(app, limits.LOCKDOWN_AT)
    return account

  gateway.store.check_domain_account = during
  sent = post_password(
    visitor,
    forward_auth(visitor, MEALIE_HOST),
    PASSWORD,
    address="203.0.113.7",
    code=otp.now(),
  )
  assert sent.status_code == 429 and "retry-after" in sent.headers
  assert "location" not in sent.headers
