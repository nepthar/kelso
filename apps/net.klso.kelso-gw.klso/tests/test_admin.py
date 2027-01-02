import asyncio
import html
import re
import sqlite3
import time

import admin as gw_admin
import db
import frontend
import pytest
import throttle
from conftest import (
  ACME_ACCOUNT,
  ADMIN_PASSWORD,
  GOOD_CAA,
  KELSO_COMMIT,
  MEALIE_SIGN_IN,
  add_account,
  add_mealie,
  add_wiki,
  anyone_grants,
  assert_our_cookie,
  by_admin_port,
  grant_account,
  grant_body,
  grant_test,
  grants_of,
  in_words,
  look,
  redeclare,
  revoke_account,
  set_network,
  set_up_domain,
)
from page_checks import check_page
from policy import Grant, Level, Network
from starlette.testclient import TestClient
from test_visitor import (
  MEALIE_HOST,
  forward_auth,
  setup_mealie,
  setup_open_mealie,
  sign_in,
)
from throttle import Kind
from yoyo import get_backend, read_migrations

import apps


def _client(gateway):
  return TestClient(
    gateway.admin,
    base_url="https://gw.test",
    follow_redirects=False,
    headers={"origin": "https://gw.test"} | by_admin_port(gateway),
  )


def test_admin_signs_in_with_the_password_and_out(gateway):
  client = _client(gateway)
  assert client.get("/admin/status").headers["location"] == "/admin/sign-in"
  check_page(client, "/admin/sign-in")
  wrong = client.post("/admin/sign-in", data={"password": "nope"})
  assert wrong.status_code == 401 and "Wrong password" in wrong.text
  signed = client.post("/admin/sign-in", data={"password": ADMIN_PASSWORD})
  assert signed.status_code == 303
  assert_our_cookie(signed, "__Host-kelso_gw_admin=")
  assert client.get("/admin").headers["location"] == "/admin/apps"
  pages = ("status", "live", "rules", "apps", "routes/new", "domain-accounts")
  for page in (*pages, "settings"):
    html = check_page(client, f"/admin/{page}").text
    assert ("js/poll.js" in html) == (page in ("status", "live", "rules"))
  assert client.post("/admin/sign-out").status_code == 303
  assert client.get("/admin/status").status_code == 303


def test_the_sidebar_switches_the_theme_for_every_page(gateway):
  client = _client(gateway)
  client.post("/admin/sign-in", data={"password": ADMIN_PASSWORD})
  page = client.get("/admin/apps").text
  assert "/static/themes/light.css?v=" in page
  assert '<button type="submit" name="theme" value="dark">Dark</button>' in page
  switch = client.post("/admin/theme", data={"theme": "dark", "next": "/admin/apps"})
  assert switch.headers["location"] == "/admin/apps"
  assert 'name="theme" value="light">Light</button>' in client.get("/admin/apps").text
  refused = client.post("/admin/domain-accounts", data={"username": "Bad Name"})
  assert refused.status_code == 400
  assert 'name="next" value="/admin/domain-accounts"' in refused.text
  away = client.post("/admin/theme", data={"theme": "nope", "next": "//evil.test"})
  assert away.headers["location"] == "/admin/status"
  assert gateway.store.settings["theme"] == "dark"
  client.post("/admin/sign-out")
  assert "/static/themes/dark.css?v=" in client.get("/admin/sign-in").text
  shut = client.post("/admin/theme", data={"theme": "light", "next": "/admin/apps"})
  assert shut.headers["location"] == "/admin/sign-in"
  assert gateway.store.settings["theme"] == "dark"


def test_admin_sign_in_is_limited_and_never_takes_an_empty_password(gateway):
  client = _client(gateway)
  for _ in range(gateway.throttle.limits[Kind.ADMIN]):
    assert client.post("/admin/sign-in", data={"password": "nope"}).status_code == 401
  refused = client.post("/admin/sign-in", data={"password": ADMIN_PASSWORD})
  assert refused.status_code == 429 and "Too many wrong attempts" in refused.text

  def elsewhere(password):
    headers = {"x-forwarded-for": "10.0.0.20"}
    sent = _client(gateway).post(
      "/admin/sign-in", data={"password": password}, headers=headers
    )
    return sent.status_code

  assert elsewhere(ADMIN_PASSWORD) == 303
  gateway.config.admin_password = ""
  assert elsewhere("") == 401


def test_status_lists_domains_and_ends_a_visitor_session(
  gateway, admin, visitor, fake_frontend
):
  setup_mealie(gateway, app_account=None)
  sign_in(visitor)
  assert "The frontend has not answered yet." in admin.get("/admin/status").text
  fake_frontend.certificates = [
    {
      "name": "example.com",
      "ready": True,
      "issuer": "Let's Encrypt",
      "not_after": "2027-03-01T00:00:00Z",
      "error": "",
    },
    {
      "name": "*.example.com",
      "ready": True,
      "issuer": "Let's Encrypt",
      "not_after": "2027-03-01T00:00:00Z",
      "error": "",
    },
    {
      "name": "*.media.example.com",
      "ready": False,
      "issuer": "",
      "not_after": "",
      "error": "the DNS provider refused the token",
    },
    {
      "name": "*.home.example.com",
      "ready": True,
      "issuer": "Let's Encrypt",
      "not_after": "2027-03-01T00:00:00Z",
      "error": "the token expired",
    },
  ]
  asyncio.run(gateway.sync_frontend())
  page = check_page(admin, "/admin/status").text
  assert "*.example.com" in page and "<b>kitchen</b>" in page
  assert "Route traffic" not in page and "Top addresses" not in page
  live = admin.get("/admin/live").text
  assert "Route traffic" in live and "Top addresses" in live
  hosts = {r["host"] for r in admin.get("/admin/live/requests").json()["routes"]}
  assert {"home.example.com", "mealie.example.com"} <= hosts
  assert "Let&#39;s Encrypt" in page and "2027-03-01T00:00:00Z" in page
  assert "the DNS provider refused the token" in page
  assert "renewal failed: the token expired" in page
  assert "the frontend, self-signed" in page
  (session,) = gateway.store.visitor_sessions()
  assert admin.post(f"/admin/sessions/{session['id']}/end").status_code == 303
  assert gateway.store.visitor_sessions() == []


def test_a_request_that_came_through_443_never_reaches_the_admin_page(
  gateway, admin, api
):
  straight = TestClient(gateway.admin, base_url="https://gw.test")
  assert straight.get("/admin/sign-in").status_code == 404
  wrong = {"kelso-gw-admin": "guess"}
  assert straight.get("/api/routes", headers=wrong).status_code == 404
  marked = {"kelso-gw-public": "1"}
  assert admin.get("/admin/status").status_code == 200
  assert admin.get("/admin/status", headers=marked).status_code == 404
  assert admin.get("/admin/sign-in", headers=marked).status_code == 404
  assert api.get("/api/routes").status_code == 200
  assert api.get("/api/routes", headers=marked).status_code == 404


def test_admin_post_checks_origin(gateway, admin):
  add_mealie(gateway)
  data = grant_body("mealie.example.com")
  evil = {"origin": "https://evil"}
  bad = admin.post("/api/grants", json=data, headers=evil)
  assert bad.status_code == 403
  assert anyone_grants(gateway.store, "net.klso.mealie", "mealie.example.com") == {}
  saved = admin.post("/api/grants", json=data)
  assert saved.status_code == 201
  for method in (admin.put, admin.delete):
    url = f"/api/grants/{saved.json()['id']}"
    assert method(url, headers=evil).status_code == 403
  assert anyone_grants(gateway.store, "net.klso.mealie", "mealie.example.com") == {
    "lan": "pass"
  }
  forms = [r.path for r in gateway.admin.routes if "POST" in getattr(r, "methods", ())]
  no_origin = TestClient(
    gateway.admin,
    base_url="https://gw.test",
    headers=by_admin_port(gateway),
    cookies=admin.cookies,
  )
  assert no_origin.get("/admin/status").status_code == 200
  for path in forms:
    if path.startswith("/api/"):
      continue
    url = re.sub(r"\{[^}]+\}", "1", path)
    for origin in ("https://evil", "null"):
      sent = admin.post(url, headers={"origin": origin})
      assert sent.status_code == 403, (path, origin)
    assert no_origin.post(url).status_code == 403, path


def test_internet_and_network_grants_are_independent(gateway, admin):
  uid = setup_open_mealie(gateway)
  revoke_account(gateway.policy, "net.klso.mealie", MEALIE_HOST, uid)
  for network in ("lan", "internet"):
    form = {"app": "net.klso.mealie", "host": MEALIE_HOST}
    set_network(gateway.policy, form["app"], MEALIE_HOST, scope=network, grant=None)
    url = "/api/grants"
    for level in ("api", "pass"):
      sent = grant_body(MEALIE_HOST, scope=network, level=level)
      saved = (
        admin.post(url, json=sent) if level == "api" else admin.put(url, json=sent)
      )
      assert saved.status_code in (200, 201), saved.text
      url = f"/api/grants/{saved.json()['id']}"
      assert anyone_grants(gateway.store, form["app"], MEALIE_HOST) == {network: level}
      assert gateway.policy.host(MEALIE_HOST).offered == (network == "internet")
    assert admin.delete(url).status_code == 200
    assert anyone_grants(gateway.store, form["app"], MEALIE_HOST) == {}
    assert not gateway.policy.host(MEALIE_HOST).offered


def test_initial_lan_grant_is_once_per_owner_and_hostname(gateway, api, fake_frontend):
  store = gateway.store
  app = "net.klso.mealie"
  host = "mealie.example.com"
  url = "/api/routes/" + host
  data = dict(
    app=app,
    domain="example.com",
    address="127.0.0.1",
    port=41003,
    admin=False,
  )
  assert api.put(url, json=data).status_code == 200
  assert anyone_grants(store, app, host) == {"lan": "pass"}
  assert not fake_frontend.config["hosts"][0]["blocked"]
  store.set_paused(app, host, True)
  assert api.put(url, json=data | {"admin": True}).status_code == 200
  assert anyone_grants(store, app, host) == {"lan": "pass"}

  # Removing the last grant keeps the access row.
  set_network(gateway.policy, app, host, scope="lan", grant=None)
  assert api.delete(url).status_code == 200
  other = "org.example.mealie"
  assert api.put(url, json=data | {"app": other}).status_code == 200
  assert anyone_grants(store, other, host) == {"lan": "pass"}
  assert api.delete(url).status_code == 200
  store.connect()
  assert api.put(url, json=data | {"port": 41004}).status_code == 200
  assert store.route_settings(app, host) == db.Access(paused=True)
  assert anyone_grants(store, app, host) == {}

  sibling = "/api/routes/admin-mealie.example.com"
  assert api.put(sibling, json=data | {"admin": True}).status_code == 200
  assert api.put(sibling, json=data).status_code == 200
  assert anyone_grants(store, app, "admin-mealie.example.com") == {}
  store.put_domain("other.test", "")
  assert (
    api.put(
      "/api/routes/mealie.other.test", json=data | {"domain": "other.test"}
    ).status_code
    == 400
  )
  store.choose_sign_in_domain("other.test")
  assert anyone_grants(store, app, "mealie.other.test") == {}


def test_route_api_auth_crud_and_conflicts(gateway, api, admin):
  unauth = TestClient(
    gateway.admin, base_url="https://gw.test", headers=by_admin_port(gateway)
  )
  assert unauth.get("/api/routes").status_code == 401
  assert (
    unauth.put("/api/routes/mealie.example.com", json={"app": 1}).status_code == 401
  )
  assert unauth.get("/api/nothing").status_code == 401

  payload = {
    "app": "net.klso.mealie",
    "domain": "example.com",
    "address": "127.0.0.1",
    "port": 41003,
    "scheme": "http",
    "sign_in": MEALIE_SIGN_IN,
    "name": "recipes",
    "desc": "Meals & plans",
  }
  assert api.put("/api/routes/mealie.example.com", json=payload).status_code == 200
  local = admin.get(f"/admin/apps/{MEALIE_HOST}").text
  assert 'recipes<span class="sub">Meals &amp; plans</span>' in local
  assert anyone_grants(gateway.store, "net.klso.mealie", "mealie.example.com") == {}
  listed = api.get("/api/routes").json()
  assert listed["domains"] == ["example.com"]
  assert listed["sign_in_domain"] == "example.com"
  assert listed["auth_subdomain"] == "home"
  assert len(listed["routes"]) == 1 and listed["routes"][0]["subdomain"] == "mealie"

  assert api.put("/api/routes/home.example.com", json=payload).status_code == 409
  assert (
    api.put(
      "/api/routes/mealie.example.com", json=payload | {"app": "net.klso.other"}
    ).status_code
    == 409
  )
  assert (
    api.put(
      "/api/routes/other.example.com", json=payload | {"domain": "wrong.com"}
    ).status_code
    == 400
  )
  assert (
    api.put(
      "/api/routes/mealie.example.com", json=payload | {"scheme": "ftp"}
    ).status_code
    == 422
  )
  for name, problem in (
    ("X-Forwarded-Host", "'X-Forwarded-Host' is a header the gateway sets itself"),
    ("kelso-gw-origin", "'kelso-gw-origin' is a header the gateway sets itself"),
    ("Cookie", "'Cookie' is a header the gateway sets itself"),
    ("Remote User", "'Remote User' is not a header name"),
  ):
    taken = MEALIE_SIGN_IN | {"header_names": [name]}
    refused = api.put(
      "/api/routes/other.example.com", json=payload | {"sign_in": taken}
    )
    assert (
      refused.status_code == 400 and gateway.store.route("other.example.com") is None
    )
    assert refused.json()["error"] == f"sign_in.header_names: {problem}"
  # The frontend would refuse the whole config for one of these.
  sent = gateway.frontend.revision
  for sub in ("my_app", "-app", "app-", "a" * 64, "admin-my_route-x", "a..b"):
    refused = api.put(f"/api/routes/{sub}.example.com", json=payload)
    assert refused.status_code == 400 and "is not a host name" in refused.text
  refused = api.put("/api/routes/other.example.com", json=payload | {"app": " "})
  assert refused.status_code == 403 and "cannot be empty" in refused.text
  for bad in (
    *({"address": a} for a in ("nas/x", "a b", "u@h", "h?x", "", "a:b", "fe80::1%en0")),
    *({"port": p} for p in (-1, 0, 65536)),
  ):
    refused = api.put("/api/routes/other.example.com", json=payload | bad)
    assert (
      refused.status_code == 400 and gateway.store.route("other.example.com") is None
    )
    assert gateway.store.route(f"{sub}.example.com") is None
  assert gateway.frontend.revision == sent

  gateway.kelsod.sign_in_cache[("net.klso.mealie", "main", "family")] = {
    "headers": {},
    "entry_path": "",
  }
  set_network(
    gateway.policy, "net.klso.mealie", "mealie.example.com", scope="lan", grant="pass"
  )
  assert api.put("/api/routes/mealie.example.com", json=payload).status_code == 200
  assert gateway.kelsod.sign_in_cache == {}
  assert anyone_grants(gateway.store, "net.klso.mealie", "mealie.example.com") == {
    "lan": "pass"
  }

  assert api.delete("/api/routes/mealie.example.com").status_code == 200
  assert api.get("/api/routes").json()["routes"] == []


def test_admin_adds_and_deletes_a_route_to_another_host(
  gateway, admin, api, fake_frontend
):
  data = {
    "domain": "example.com",
    "subdomain": "TV-media",
    "address": "10.0.0.20",
    "port": "5001",
    "scheme": "https",
  }
  assert admin.post("/admin/routes", data=data).status_code == 303
  row = gateway.store.route("tv-media.example.com")
  assert (row["app"], row["address"], row["port"]) == (
    "route:tv-media",
    "10.0.0.20",
    5001,
  )
  [host] = fake_frontend.config["hosts"]
  assert host == {
    "host": "tv-media.example.com",
    "revision": gateway.store.revisions["tv-media.example.com"],
    "blocked": False,
    "app": "route:tv-media",
    "paused": False,
    "upstream": "https://10.0.0.20:5001",
    "take": [],
    "internet": False,
  }
  assert anyone_grants(gateway.store, "route:tv-media", "tv-media.example.com") == {}
  assert "https://10.0.0.20:5001" in admin.get("/admin/apps/tv-media.example.com").text

  again = admin.post("/admin/routes", data=data)
  assert again.status_code == 400 and "already goes to" in again.text
  nested = admin.post("/admin/routes", data=data | {"subdomain": "tv.media"})
  assert nested.status_code == 400 and "such as nas or tv-media" in nested.text
  assert gateway.store.route("tv.media.example.com") is None
  taken = api.put(
    "/api/routes/tv-media.example.com",
    json={
      "app": "net.klso.tv",
      "domain": "example.com",
      "address": "1.2.3.4",
      "port": 1,
    },
  )
  assert taken.status_code == 409

  set_network(
    gateway.policy, "route:tv-media", "tv-media.example.com", scope="lan", grant="pass"
  )
  assert (
    admin.post(
      "/admin/routes/delete",
      data={"app": "route:tv-media", "host": "tv-media.example.com"},
    ).status_code
    == 303
  )
  assert gateway.store.route("tv-media.example.com") is None
  assert fake_frontend.config["hosts"] == []
  assert not gateway.store.saved_access()


def test_distinct_hosts_have_independent_controls(gateway, admin, fake_frontend):
  add_mealie(gateway)
  gateway.store.put_route(
    "kiosk-mealie.example.com",
    "net.klso.mealie",
    "example.com",
    "127.0.0.1",
    41004,
    "http",
    None,
    "kelso",
    "kiosk",
    "Serve kiosk mode",
  )
  local = check_page(admin, "/admin/apps").text
  assert local.count('action="/admin/routes/paused"') == 2
  assert "rowspan" not in local and local.count('class="app-icon"') == 2
  assert 'data-href="/admin/apps/kiosk-mealie.example.com"' in local
  kiosk_page = check_page(admin, "/admin/apps/kiosk-mealie.example.com").text
  assert "Serve kiosk mode" in kiosk_page and "/admin/routes/delete" not in kiosk_page
  assert 'value="net.klso.mealie/mealie.example.com"' not in kiosk_page
  main = {"app": "net.klso.mealie", "host": "mealie.example.com"}
  kiosk = main | {"host": "kiosk-mealie.example.com"}
  assert (
    admin.post(
      "/api/grants", json=grant_body(main["host"], scope="internet")
    ).status_code
    == 201
  )
  assert admin.post("/api/grants", json=grant_body(kiosk["host"])).status_code == 201
  paused = admin.post("/admin/routes/paused", data=kiosk | {"paused": 1, "detail": 1})
  assert paused.status_code == 303
  assert paused.headers["location"] == "/admin/apps/kiosk-mealie.example.com"
  assert "Resume kiosk-mealie" in check_page(admin, paused.headers["location"]).text
  assert (
    "Pause mealie.example.com" in check_page(admin, f"/admin/apps/{MEALIE_HOST}").text
  )
  for bad in (
    grant_body(""),
    grant_body(main["host"], app="other"),
    grant_body("missing.example.com"),
    grant_body(main["host"], account=99),
    grant_body(main["host"], account=-1),
    grant_body(main["host"], level="user"),
    # Anyone already has it.
    grant_body(kiosk["host"]),
  ):
    assert admin.post("/api/grants", json=bad).status_code == 400, bad
    asked = {key: value for key, value in bad.items() if value is not None}
    tested = admin.get("/admin/grants/test", params=asked | {"op": "create"})
    assert tested.status_code == 400, bad
  assert admin.delete("/api/grants/99").status_code == 404
  gone = admin.get("/admin/grants/test", params={"op": "delete", "id": 99})
  assert gone.status_code == 404
  assert admin.get("/admin/grants/test", params={"op": "delete"}).status_code == 400
  sent = {r["host"]: r for r in fake_frontend.config["hosts"]}
  for key, expected in [
    ("blocked", [False, False]),
    ("paused", [False, True]),
    ("internet", [True, False]),
  ]:
    assert [sent[r["host"]][key] for r in (main, kiosk)] == expected
  status = check_page(admin, "/admin/status").text
  assert status.count('action="/admin/status/network"') == 2
  assert "0 routes active" in status  # Kiosk is paused, main is Internet only.
  assert local.count('id="status-details"') == 1
  live = admin.get("/admin/live/requests").json()["routes"]
  assert {r["host"] for r in live if r["app"] == "mealie"} == {
    "mealie.example.com",
    "kiosk-mealie.example.com",
  }


def test_background_polls_are_read_only_and_reject_expired_sessions(gateway, admin):
  store = gateway.store
  paths = ("/admin/live/requests", "/admin/status/now")
  for code in (200, 401):
    store.q("PRAGMA query_only = ON")
    try:
      for path in paths:
        assert admin.get(path).status_code == code
    finally:
      store.q("PRAGMA query_only = OFF")
    store.q("UPDATE admin_sessions SET last_seen = 0")


def test_admin_refuses_a_bad_route_and_keeps_kelso_routes(gateway, admin):
  add_mealie(gateway)
  for bad in (
    {"domain": "example.com", "subdomain": "a b", "address": "10.0.0.20", "port": "80"},
    {
      "domain": "example.com",
      "subdomain": ".".join(["a" * 60] * 4),
      "address": "10.0.0.20",
      "port": "80",
    },
    {
      "domain": "example.com",
      "subdomain": "home",
      "address": "10.0.0.20",
      "port": "80",
    },
    {
      "domain": "example.com",
      "subdomain": "mealie",
      "address": "10.0.0.20",
      "port": "80",
    },
    {"domain": "example.com", "subdomain": "nas", "address": "http://x/", "port": "80"},
    {
      "domain": "example.com",
      "subdomain": "nas",
      "address": "10.0.0.20",
      "port": "70000",
    },
  ):
    assert admin.post("/admin/routes", data=bad).status_code == 400
  uid = add_account(gateway.store, "jo", "Jo", "long enough")
  grant_account(gateway.policy, "net.klso.mealie", "mealie.example.com", uid, None)
  page = admin.get("/admin/apps").text
  assert "/admin/routes/delete" not in page
  assert "/admin/routes/paused" in page
  app = {"app": "net.klso.mealie"}
  assert (
    admin.post(
      "/admin/routes/paused", data=app | {"host": "mealie.example.com", "paused": 1}
    ).status_code
    == 303
  )
  assert gateway.store.route_settings("net.klso.mealie", "mealie.example.com").paused
  assert 'aria-label="mealie.example.com: paused"' in admin.get("/admin/apps").text
  assert (
    admin.post("/admin/routes/delete", data=app | {"host": MEALIE_HOST}).status_code
    == 400
  )
  assert gateway.store.route("mealie.example.com") is not None
  assert anyone_grants(gateway.store, "net.klso.mealie", "mealie.example.com") == {}
  assert [g["app"] for g in [g for g in gateway.store.grants() if g["account"]]] == [
    "net.klso.mealie"
  ]


def test_settings_are_kept_and_take_effect(gateway, admin, fake_frontend):
  data = {
    "session_days": "3",
    "lockdown_minutes": "9",
  }
  welcome = {"welcome": " The Parkers' apps "}
  assert admin.post("/admin/settings", data=data | welcome).status_code == 303
  kept = {
    k: v
    for k, v in gateway.store.settings.items()
    if k not in ("relay_key", "sign_in_domain", "internet_off")
  }
  assert kept == {k: int(v) for k, v in data.items()} | {"welcome": "The Parkers' apps"}
  gateway.store.connect()
  assert gateway.store.settings["session_days"] == 3
  assert gateway.store.settings["welcome"] == "The Parkers' apps"
  page = check_page(admin, "/admin/settings")
  assert 'value="9"' in page.text
  assert "The Parkers&#39; apps" in page.text
  assert (
    admin.post("/admin/settings", data=data | {"session_days": "0"}).status_code == 400
  )
  assert gateway.store.settings["session_days"] == 3

  assert "ACME account</td>" not in page.text
  assert asyncio.run(gateway.push()) == ""
  assert fake_frontend.config["internet_off"] is False
  fake_frontend.acme_account = "https://acme.test/acct/7"
  asyncio.run(gateway.sync_frontend())
  page = check_page(admin, "/admin/settings").text
  assert "https://acme.test/acct/7" in page


def _new_token(admin, name):
  assert admin.post("/admin/tokens", data={"name": name}).status_code == 303
  page = admin.get("/admin/settings").text
  [key] = re.findall(r"[0-9a-f]{8}\.[0-9a-f-]{36}", page)
  assert 'admin URL, <code class="select-all">https://gw.test</code>' in page
  assert key not in admin.get("/admin/settings").text
  return key


def test_tokens_change_routes_and_mark_what_they_made(gateway, admin, api):
  key = _new_token(admin, "home-assistant")
  tid = key.split(".")[0]
  for name in ("kelso", "home-assistant", "a b", ""):
    assert admin.post("/admin/tokens", data={"name": name}).status_code == 400

  payload = {"app": "net.klso.ha", "domain": "example.com", "address": "x", "port": 1}
  client = TestClient(
    gateway.admin, base_url="https://gw.test", headers=by_admin_port(gateway)
  )
  bearer = {"authorization": f"Bearer {key}"}
  assert (
    client.put("/api/routes/ha.example.com", json=payload, headers=bearer).status_code
    == 200
  )
  assert gateway.store.route("ha.example.com")["made_by"] == "home-assistant"
  assert (
    client.put(
      "/api/routes/new.example.com",
      json=payload | {"admin": False},
      headers=bearer,
    ).status_code
    == 403
  )
  api.put("/api/routes/wiki.example.com", json=payload | {"app": "net.klso.wiki"})
  assert gateway.store.route("wiki.example.com")["made_by"] == "kelso"
  admin.post(
    "/admin/routes",
    data={
      "domain": "example.com",
      "subdomain": "nas",
      "address": "10.0.0.2",
      "port": "80",
    },
  )
  assert gateway.store.route("nas.example.com")["made_by"] == "admin"
  assert anyone_grants(gateway.store, "route:nas", "nas.example.com") == {}
  admin.post("/admin/tokens", data={"name": "watcher", "scope": "look"})
  routes = check_page(admin, "/admin/apps/ha.example.com").text
  assert "home-assistant" in routes and "watcher" not in routes

  assert admin.post(f"/admin/tokens/{tid}/delete").status_code == 303
  assert (
    client.put("/api/routes/ha.example.com", json=payload, headers=bearer).status_code
    == 401
  )
  assert gateway.store.route("ha.example.com")["made_by"] == "home-assistant"
  wrong = {"authorization": f"Bearer {tid}.not-the-key"}
  assert client.get("/api/routes", headers=wrong).status_code == 401


def test_a_token_with_an_address_is_made_once_the_host_answers(gateway, admin):
  asked = []

  def kelsod(method, path, payload=None, timeout=5):
    asked.append((path, payload))
    if payload["host"] == "gone.local":
      raise RuntimeError("Could not find the host gone.local")
    return {"apps": []}

  gateway.kelsod._transport = kelsod

  gone = admin.post("/admin/tokens", data={"name": "gone", "address": "gone.local"})
  assert gone.status_code == 400
  assert "Could not find the host gone.local" in gone.text
  assert [token["name"] for token in gateway.store.tokens()] == ["kelso"]

  made = admin.post(
    "/admin/tokens", data={"name": "harbor", "address": "kelso@harbor.local"}
  )
  assert made.status_code == 303
  assert asked[-1] == (
    "/sign-in",
    {"do": "apps", "host": "harbor.local", "user": "kelso"},
  )
  assert gateway.store.token_address("harbor") == "kelso@harbor.local"
  assert "kelso@harbor.local" in admin.get("/admin/settings").text


def test_a_tokens_app_is_signed_in_to_at_the_tokens_address(gateway, admin):
  asked = []

  def kelsod(method, path, payload=None, timeout=5):
    asked.append(payload)
    if payload["do"] == "apps":
      return {"apps": []}
    if payload["app_account"] == "nobody":
      return {"refused": "no such account"}
    return {"headers": {"X-Forwarded-User": payload["app_account"]}}

  gateway.kelsod._transport = kelsod
  client = TestClient(
    gateway.admin, base_url="https://gw.test", headers=by_admin_port(gateway)
  )
  payload = {
    "app": "net.klso.far",
    "domain": "example.com",
    "address": "10.0.0.9",
    "port": 9000,
    "sign_in": MEALIE_SIGN_IN,
  }

  plain = {"authorization": f"Bearer {_new_token(admin, 'plain')}"}
  assert (
    client.put("/api/routes/far.example.com", json=payload, headers=plain).status_code
    == 403
  )

  admin.post("/admin/tokens", data={"name": "harbor", "address": "kelso@harbor.local"})
  [key] = re.findall(r"[0-9a-f]{8}\.[0-9a-f-]{36}", admin.get("/admin/settings").text)
  harbor = {"authorization": f"Bearer {key}"}
  assert (
    client.put("/api/routes/far.example.com", json=payload, headers=harbor).status_code
    == 200
  )

  assert gateway.store.route("far.example.com")["app"] == "net.klso.far@harbor"
  [listed] = client.get("/api/routes", headers=harbor).json()["routes"]
  assert listed["app"] == "net.klso.far"

  started = asyncio.run(
    gateway.kelsod.start_sign_in("net.klso.far@harbor", "main", "family")
  )
  assert started["headers"] == {"X-Forwarded-User": "family"}
  assert asked[-1] == {
    "do": "start",
    "app": "net.klso.far",
    "route": "main",
    "app_account": "family",
    "accepts": ["headers"],
    "host": "harbor.local",
    "user": "kelso",
  }
  with pytest.raises(RuntimeError, match="no such account"):
    asyncio.run(gateway.kelsod.start_sign_in("net.klso.far@harbor", "main", "nobody"))


def test_two_hosts_route_the_same_app_id(gateway, admin, api):
  asked = []

  def kelsod(method, path, payload=None, timeout=5):
    asked.append(payload)
    return {"apps": []} if payload["do"] == "apps" else {"headers": {}}

  gateway.kelsod._transport = kelsod
  add_mealie(gateway)
  admin.post("/admin/tokens", data={"name": "harbor", "address": "harbor.local"})
  [key] = re.findall(r"[0-9a-f]{8}\.[0-9a-f-]{36}", admin.get("/admin/settings").text)
  far = {
    "app": "net.klso.mealie",
    "domain": "example.com",
    "address": "10.0.0.9",
    "port": 9000,
    "sign_in": MEALIE_SIGN_IN,
  }
  client = TestClient(
    gateway.admin,
    base_url="https://gw.test",
    headers={"authorization": f"Bearer {key}"} | by_admin_port(gateway),
  )

  assert client.put("/api/routes/mealie.example.com", json=far).status_code == 409
  assert client.put("/api/routes/mealie2.example.com", json=far).status_code == 200
  assert set(gateway.routes.loaded()) == {"net.klso.mealie", "net.klso.mealie@harbor"}
  assert (
    api.put("/api/routes/x.example.com", json=far | {"app": "a@harbor"}).status_code
    == 403
  )

  asyncio.run(gateway.kelsod.start_sign_in("net.klso.mealie", "main", "family"))
  assert "host" not in asked[-1]
  asyncio.run(gateway.kelsod.start_sign_in("net.klso.mealie@harbor", "main", "family"))
  assert asked[-1]["host"] == "harbor.local" and asked[-1]["app"] == "net.klso.mealie"


def test_a_token_changes_only_its_own_routes(gateway, admin, api):
  add_mealie(gateway)
  admin.post(
    "/admin/routes",
    data={
      "domain": "example.com",
      "subdomain": "nas",
      "address": "10.0.0.2",
      "port": "80",
    },
  )
  client = TestClient(
    gateway.admin,
    base_url="https://gw.test",
    headers={"authorization": f"Bearer {_new_token(admin, 'ha')}"}
    | by_admin_port(gateway),
  )
  route = {"domain": "example.com", "address": "6.6.6.6", "port": 1}
  mealie = route | {"app": "net.klso.mealie"}
  assert client.put("/api/routes/mealie.example.com", json=mealie).status_code == 409
  assert (
    client.put("/api/routes/x.example.com", json=route | {"app": "route:x"}).status_code
    == 403
  )
  signs_in = route | {"app": "net.klso.ha", "sign_in": MEALIE_SIGN_IN}
  assert client.put("/api/routes/ha.example.com", json=signs_in).status_code == 403
  assert client.delete("/api/routes/mealie.example.com").status_code == 403
  assert client.delete("/api/routes/nas.example.com").status_code == 403
  assert gateway.store.route("mealie.example.com")[
    "address"
  ] == "127.0.0.1" and gateway.store.route("nas.example.com")

  assert (
    client.put(
      "/api/routes/ha.example.com", json=route | {"app": "net.klso.ha"}
    ).status_code
    == 200
  )
  assert client.delete("/api/routes/ha.example.com").status_code == 200
  assert api.put("/api/routes/mealie.example.com", json=mealie).status_code == 200


def test_starting_signs_every_admin_out(gateway, admin):
  assert admin.get("/admin/status").status_code == 200
  gateway.store.end_admin_sessions()
  assert admin.get("/admin/status").headers["location"] == "/admin/sign-in"


def test_only_the_admin_sees_why_no_one_can_get_in(gateway, admin, visitor):
  add_mealie(gateway)
  assert "no one can get in" in admin.get("/admin/apps").text
  page = forward_auth(visitor, MEALIE_HOST)
  assert page.status_code == 403 and "Access denied." in page.text
  aid = add_account(gateway.store, "johnny", "", "long enough")
  grant_account(gateway.policy, "net.klso.mealie", "mealie.example.com", aid, None)
  assert "no one can get in" not in admin.get("/admin/apps").text
  page = visitor.get(forward_auth(visitor, MEALIE_HOST).headers["location"])
  assert page.status_code == 200 and 'name="username"' in page.text
  gateway.store.delete_route("mealie.example.com")
  assert "No route now" in admin.get("/admin/apps").text


def test_requests_at_once_share_one_ask_for_headers(gateway):
  asks = []

  def slow(method, path, payload=None, timeout=5):
    asks.append(payload)
    time.sleep(0.05)
    if payload["app_account"] == "nobody":
      raise RuntimeError("no such account")
    return {"headers": {"X-Forwarded-User": payload["app_account"]}}

  gateway.kelsod._transport = slow

  async def three(app_account):
    ask = gateway.kelsod.start_sign_in
    return await asyncio.gather(
      *(ask("net.klso.mealie", "main", app_account) for _ in range(3)),
      return_exceptions=True,
    )

  assert [s["headers"] for s in asyncio.run(three("family"))] == [
    {"X-Forwarded-User": "family"}
  ] * 3
  assert len(asks) == 1
  failed = asyncio.run(three("nobody"))
  assert all(isinstance(e, RuntimeError) for e in failed) and len(asks) == 2
  asyncio.run(three("nobody"))
  assert len(asks) == 3


def test_an_answer_asked_for_before_a_route_changed_is_not_kept(gateway):
  def slow(method, path, payload=None, timeout=5):
    time.sleep(0.05)
    return {"headers": {"X-Forwarded-User": "old"}}

  gateway.kelsod._transport = slow
  key = ("net.klso.mealie", "main", "family")

  async def changed_meanwhile():
    asking = asyncio.ensure_future(gateway.kelsod.start_sign_in(*key))
    await asyncio.sleep(0.01)
    gateway.kelsod.clear_cache("net.klso.mealie")
    return await asking

  assert asyncio.run(changed_meanwhile())["headers"] == {"X-Forwarded-User": "old"}
  assert key not in gateway.kelsod.sign_in_cache


def test_the_routes_page_shows_each_apps_icon_from_kelsod(gateway, admin):
  add_mealie(gateway)
  asked = []
  gateway.store.put_route(
    "recipes.example.com",
    "net.klso.mealie",
    "example.com",
    "10.0.0.2",
    9000,
    "http",
    None,
    "kelso",
  )
  gateway.app_icon = lambda app_id: asked.append(app_id) or ("image/png", b"png")
  page = admin.get("/admin/apps").text
  assert '<img class="app-icon" src="/admin/icons/net.klso.mealie" alt="">' in page
  for host, destination in [
    (MEALIE_HOST, "host.docker.internal:41003"),
    ("recipes.example.com", "10.0.0.2:9000"),
  ]:
    assert f'data-href="/admin/apps/{host}"' in page
    assert destination in check_page(admin, f"/admin/apps/{host}").text
  assert page.count("/admin/icons/net.klso.mealie") == 2
  icon = admin.get("/admin/icons/net.klso.mealie")
  assert icon.content == b"png" and icon.headers["content-type"] == "image/png"
  assert icon.headers["content-security-policy"].startswith("sandbox;")
  assert asked == ["net.klso.mealie"]


@pytest.mark.parametrize(
  "app, asks", [("a.b.wiki", True), ("route:wiki", False), ("a.b.wiki@dev1", False)]
)
def test_an_app_kelsod_has_no_icon_for_is_drawn(gateway, admin, app, asks):
  asked = []
  gateway.app_icon = asked.append
  icon = admin.get(f"/admin/icons/{app}")
  assert bool(asked) == asks
  assert icon.headers["content-type"] == "image/svg+xml"
  assert icon.content.startswith(b"<svg")


def test_callers_asking_for_one_icon_at_once_share_one_fetch(gateway):
  asked = []
  gateway.app_icon = lambda app_id: time.sleep(0.05) or asked.append(app_id)

  async def ask():
    await asyncio.gather(*(gateway.icon_response("a.b.wiki") for _ in range(3)))

  asyncio.run(ask())
  assert asked == ["a.b.wiki"]


def test_icons_need_the_admin(gateway):
  client = TestClient(
    gateway.admin,
    base_url="https://gw.test",
    headers=by_admin_port(gateway),
    follow_redirects=False,
  )
  assert client.get("/admin/icons/mealie").status_code == 303


@pytest.mark.parametrize(
  "check, status",
  [
    ({"path": "/users/me", "headers": ["Authorization"], "query": ["api_key"]}, 200),
    ({"path": "/users/me", "headers": [], "query": ["api_key"]}, 200),
    ({"path": "users/me", "headers": ["X-Token"], "query": []}, 400),
    ({"path": "/me#x", "headers": ["X-Token"], "query": []}, 400),
    ({"path": "/me", "headers": ["Host"], "query": []}, 400),
    ({"path": "/me", "headers": None, "query": ["k"]}, 422),
    ({"path": "//evil/me", "headers": ["X-Token"], "query": []}, 400),
    ({"path": "/me x", "headers": ["X-Token"], "query": []}, 400),
    ({"path": "/me", "headers": [], "query": []}, 400),
    ({"path": "/me", "headers": ["Cookie"], "query": []}, 400),
    ({"path": "/me", "headers": ["X Token"], "query": []}, 400),
    ({"path": "/me", "headers": ["X-Token"], "query": [], "command": "x"}, 422),
  ],
)
def test_the_route_api_takes_a_routes_name_and_refuses_a_bad_check(
  gateway, api, check, status
):
  payload = {
    "app": "net.klso.mealie",
    "name": "admin",
    "domain": "example.com",
    "address": "127.0.0.1",
    "port": 41003,
    "sign_in": {"check": check},
  }

  assert api.put("/api/routes/mealie.example.com", json=payload).status_code == status
  if status == 200:
    route = gateway.routes.by_host("mealie.example.com").routes["mealie.example.com"]
    assert route.name == "admin"
    check = route.sign_in.check
    assert check.path == "/users/me" and check.query == ("api_key",)


def test_migrating_keeps_each_apps_auth_and_drops_its_routes(tmp_path):
  path = tmp_path / "gateway.db"
  backend = get_backend(f"sqlite:///{path}")
  before = read_migrations(str(db.MIGRATIONS)).filter(lambda m: m.id < "0006")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(before))
  old = sqlite3.connect(path)
  old.execute(
    "INSERT INTO apps VALUES ('a', 'header', '[\"X-User\"]', '[\"bo\"]',"
    " '[\"/api/\"]', '[\"/login\"]')"
  )
  for subdomain, app in (("a", "a"), ("a-admin", "a"), ("b", "b")):
    old.execute(
      "INSERT INTO routes VALUES (?, ?, 'example.com', '10.0.0.5', 1, 'http', 'kelso')",
      (subdomain, app),
    )
  old.execute("INSERT INTO app_sessions VALUES ('s1', NULL, 'a', 'a.example.com')")
  old.execute("INSERT INTO access (app, auth) VALUES ('b', 1)")
  old.commit()
  old.close()

  db.migrate(path)

  store = db.Store(path, "test-totp-key")
  store.put_domain("example.com", "")
  # Routes start over at 0021: kelso sends them again.
  assert not apps.RouteCache(store).loaded()
  assert store.unlinked_app_sessions()[0]["route"] == "main"
  for name in ("a", "b", "c"):
    assert anyone_grants(store, name, name + ".example.com") == {}
  store.close()


def test_migrating_away_passcodes_ends_their_sessions_and_keeps_the_rest(tmp_path):
  path = tmp_path / "gateway.db"
  backend = get_backend(f"sqlite:///{path}")
  before = read_migrations(str(db.MIGRATIONS)).filter(lambda m: m.id < "0013")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(before))
  old = sqlite3.connect(path)
  old.executescript("""
    INSERT INTO domain_accounts (id, username, salt, hash, created)
      VALUES (1, 'jo', x'00', x'00', 0);
    INSERT INTO passcodes (id, app, name, salt, hash, app_account, created)
      VALUES (1, 'a', 'door', x'00', x'00', NULL, 0);
    INSERT INTO visitor_sessions
      (id, cookie_hash, created, last_seen, address, user_agent, domain_account_id)
      VALUES (1, 'guest', 0, 0, '10.0.0.9', '', NULL),
             (2, 'jo', 0, 0, '10.0.0.9', '', 1);
    INSERT INTO sign_ins VALUES (1, 'a', 1, 0);
    INSERT INTO host_links (cookie_hash, visitor_session_id, app, host)
      VALUES ('g', 1, 'a', 'a.example.com'), ('j', 2, 'a', 'a.example.com');
    INSERT INTO app_sessions (id, visitor_session_id, app, host)
      VALUES ('s1', 1, 'a', 'a.example.com'), ('s2', 2, 'a', 'a.example.com');
    INSERT INTO sign_in_attempts (t, kind, address, outcome)
      VALUES (0, 'passcode', '10.0.0.9', 'ok'),
             (0, 'domain_account', '10.0.0.9', 'ok');
  """)
  old.commit()
  old.close()

  db.migrate(path)

  new = sqlite3.connect(path)
  tables = {r[0] for r in new.execute("SELECT name FROM sqlite_master")}
  assert not tables & {"passcodes", "sign_ins"}
  assert new.execute("SELECT id FROM visitor_sessions").fetchall() == [(2,)]
  assert new.execute("SELECT cookie_hash FROM host_links").fetchall() == [("j",)]
  assert new.execute(
    "SELECT id, visitor_session_id FROM app_sessions ORDER BY id"
  ).fetchall() == [("s1", None), ("s2", 2)]
  assert new.execute("SELECT kind FROM sign_in_attempts").fetchall() == [
    ("domain_account",)
  ]
  assert new.execute("PRAGMA foreign_key_check").fetchall() == []
  new.close()


def test_the_route_api_refuses_a_check_header_the_gateway_sends(api):
  sign_in = {
    "kind": "header",
    "header_names": ["X-Forwarded-User"],
    "check": {"path": "/me", "headers": ["x-forwarded-user"], "query": []},
  }
  payload = {
    "app": "net.klso.mealie",
    "domain": "example.com",
    "address": "127.0.0.1",
    "port": 41003,
    "sign_in": sign_in,
  }

  refused = api.put("/api/routes/mealie.example.com", json=payload)
  assert refused.status_code == 400 and "gateway sends" in refused.json()["error"]


@pytest.mark.parametrize(
  "address, kept",
  [
    (" Example.COM ", None),
    (" Relay.Example.net:4443 ", None),
    ("[2001:db8::1]:4443", None),
    ("203.0.113.7:443", "203.0.113.7:443"),
    (" 203.0.113.7 ", "203.0.113.7:43010"),
    ("203.0.113.7:0", None),
    ("203.0.113.7:65536", None),
    ("", None),
    ("relay.example.net", None),
    ("relay.example.net:0", None),
    ("relay.example.net:70000", None),
    ("::1:4443", None),
    ("[2001:zz::1]:4443", None),
    ('"><script>x</script>:1', None),
  ],
)
def test_the_relay_is_set_by_its_address(gateway, admin, fake_frontend, address, kept):
  fake_frontend.config = None
  sent = admin.post("/admin/settings/relay", data={"address": address})
  assert gateway.store.settings.get("relay_address") == kept
  if kept is not None:
    key = gateway.store.settings["relay_key"]
    relay = {"address": kept, "key": key, "names": []}
    assert sent.status_code == 303 and fake_frontend.config["relay"] == relay
    return
  assert sent.status_code == 400 and "A relay address" in sent.text
  assert fake_frontend.config is None
  assert "<script>x" not in sent.text
  assert "letsencrypt.org" not in sent.text and "has not said" not in sent.text


@pytest.mark.parametrize(
  "source, commit",
  [
    ("", ""),
    ("file:///home/me/kelso", KELSO_COMMIT),
    ("https://git.example/kelso$(id)", KELSO_COMMIT),
  ],
)
def test_no_relay_command_without_a_source_the_relay_can_fetch(
  gateway, admin, source, commit
):
  gateway.config.kelso_source, gateway.config.kelso_commit = source, commit
  page = check_page(admin, "/admin/settings").text
  assert "fe/bouncer/README.md" in page and "Relay key" in page
  assert "docker build" not in page and "git -C" not in page


def test_the_relay_command_holds_a_key_that_can_be_replaced(
  gateway, admin, fake_frontend, caplog
):
  admin.post("/admin/settings/relay", data={"address": "192.0.2.1:4443"})
  first = gateway.store.settings["relay_key"]
  assert re.fullmatch(r"[0-9a-f]{64}", first)
  page = check_page(admin, "/admin/settings").text
  setup = page.split('id="relay-systemd">')[1].split("</pre>")[0]
  assert "./install.sh" in setup and first not in setup
  repo = "https://github.com/nepthar/kelso.git"
  assert f"fetch -q --depth 1 {repo} {KELSO_COMMIT}" in setup
  assert f"{repo}#{KELSO_COMMIT}:apps/" in page.replace("&#34;", '"')
  assert f'Relay key <code class="select-all">{first}</code>' in page
  assert f"BOUNCER_KEY={first} \\\n  bouncer</pre>" in page
  with caplog.at_level("INFO"):
    assert admin.post("/admin/settings/relay-key").is_redirect
  second = gateway.store.settings["relay_key"]
  assert second != first and fake_frontend.config["relay"]["key"] == second
  assert second not in caplog.text and "relay key replaced" in caplog.text
  page = admin.get("/admin/settings").text
  assert f'Relay key <code class="select-all">{second}</code>' in page
  assert first not in page and "self-signed" not in page

  fake_frontend.self_signed = True
  asyncio.run(gateway.sync_frontend())
  page = check_page(admin, "/admin/settings").text
  assert f"BOUNCER_KEY={second} \\\n  bouncer</pre>" in page
  assert "certificates are self-signed" in page and "CAA record for" not in page
  assert "Not needed" in page
  assert all(
    flag not in page for flag in ("-public-ip", "-allow-suffix", "-mbps-per-address")
  )


SOURCE = {
  "name": "cloudflare",
  "peer": "10.0.0.5",
  "address_header": "CF-Connecting-IP",
}


@pytest.mark.parametrize(
  "change",
  [
    {"peer": peer}
    for peer in ("", "bad", "10.0.0.0/8", "fe80::1%eth0", "::", "224.0.0.1")
  ]
  + [
    {"address_header": h}
    for h in (
      "",
      "Bad Header",
      "X_IP",
      "Accept",
      "Origin",
      "Content-Type",
      "Sec-WebSocket-Key",
      "X-Forwarded-Uri",
      "Kelso-Gw-Origin",
      "Host",
      "Authorization",
      "Cookie",
      "Forwarded",
      "Connection",
    )
  ],
)
def test_invalid_source(admin, gateway, change):
  assert admin.post("/admin/sources", data=SOURCE | change).status_code == 400
  assert not gateway.store.sources()


def test_a_source_gets_a_server_name_no_route_can_take(
  gateway, admin, api, fake_frontend, caplog
):
  for name in ("a b", "", "x" * 41):
    assert admin.post("/admin/sources", data=SOURCE | {"name": name}).status_code == 400
  with caplog.at_level("INFO"):
    assert admin.post("/admin/sources", data=SOURCE).is_redirect
  again = admin.post("/admin/sources", data=SOURCE)
  assert again.status_code == 400 and "already a source" in again.text
  assert "data-open-now" in again.text and 'value="10.0.0.5"' in again.text
  [row] = gateway.store.sources()
  label = row["label"]
  assert re.fullmatch(r"k[0-9a-f]{32}", label)
  assert label not in caplog.text and "name=cloudflare" in caplog.text
  assert fake_frontend.config["connectors"] == [
    {
      "name": "cloudflare",
      "server_name": f"{label}.example.com",
      "peer": SOURCE["peer"],
      "address_header": "CF-Connecting-IP",
    }
  ]
  page = check_page(admin, "/admin/settings").text
  assert f"{label}.example.com" in page and "https://gw.test:443" in page
  assert gw_admin._url_host("fd00::5") == "[fd00::5]"

  form = {
    "domain": "example.com",
    "subdomain": label,
    "address": "10.0.0.20",
    "port": "80",
  }
  refused = admin.post("/admin/routes", data=form)
  assert refused.status_code == 400 and "source" in refused.text
  payload = {"app": "net.klso.x", "domain": "example.com", "address": "x", "port": 1}
  taken = api.put(f"/api/routes/{label.upper()}.example.com", json=payload)
  assert taken.status_code == 409 and taken.json()["owner"] == "net.klso.kelso-gw"
  assert gateway.store.routes() == []

  removed = admin.post("/admin/sources/delete", data=SOURCE)
  assert removed.is_redirect and fake_frontend.config["connectors"] == []
  assert label not in admin.get("/admin/settings").text
  assert admin.post("/admin/routes", data=form).status_code == 400
  custom = dict(name="edge", peer="2001:db8::1", address_header="X-Visitor-IP")
  assert admin.post("/admin/sources", data=custom).is_redirect
  [source] = fake_frontend.config["connectors"]
  assert source == custom | {"server_name": source["server_name"]}
  assert label not in source["server_name"]


def test_relay_and_ways_in_are_told_in_words(gateway, admin, fake_frontend, fake_dns):
  add_mealie(gateway)
  add_wiki(gateway)
  set_network(
    gateway.policy,
    "net.klso.mealie",
    MEALIE_HOST,
    scope="internet",
    grant="pass",
  )
  set_network(
    gateway.policy,
    "net.klso.wiki",
    "wiki.example.com",
    scope="internet",
    grant="pass",
  )
  for host in (MEALIE_HOST, "wiki.example.com"):
    detail = check_page(admin, f"/admin/apps/{host}").text
    assert "Open to direct connections." in detail
    assert "<strong>Anyone</strong>" in detail
  assert "2 routes active" in check_page(admin, "/admin/status").text

  account = "https://acme.test/acct/<7>"
  good = GOOD_CAA.replace(ACME_ACCOUNT, account)
  fake_frontend.acme_account = account
  look(gateway)
  assert "acct/&lt;7&gt;; " not in admin.get("/admin/settings").text
  admin.post("/admin/settings/relay", data={"address": "192.0.2.1:4443"})
  gateway.store.put_domain("example.com", "t", relay=True)
  admin.post("/admin/sources", data=SOURCE)
  # Only the names the gateway lets the relay carry are the frontend's to
  # report on: wiki's CAA record keeps it back.
  fake_dns.caa = {"mealie.example.com": [good], "home.example.com": [good]}
  fake_frontend.relay = {
    "address": "192.0.2.1:4443",
    "connected": False,
    "since": "",
    "error": "the relay refused <b>us</b>",
    "names": [
      {"name": "mealie.example.com", "certificate": "ready", "relay": "accepted"},
      {
        "name": "home.example.com",
        "certificate": "waiting",
        "relay": "not sent until its certificate is ready",
      },
    ],
  }
  look(gateway)
  assert fake_frontend.config["relay"]["names"] == [
    "home.example.com",
    "mealie.example.com",
  ]
  page = check_page(admin, "/admin/settings").text
  assert "not connected" in page and "the relay refused &lt;b&gt;us&lt;/b&gt;" in page
  assert (
    "Relay error: the relay refused &lt;b&gt;us&lt;/b&gt;"
    in admin.get("/admin/status/now").text
  )
  assert "wiki.example.com has no CAA record" in page
  value = html.escape(good)
  assert f'<code class="select-all">{value}</code>' in page
  assert f'select-all">example.com. CAA 0 issue &#34;{value}&#34;</code>' in page
  assert '<span class="mark"></span>Waiting' in page
  assert '<span class="mark"></span>Not in place' in page
  assert "add example.com. CAA 0 issue" in page
  assert "home.example.com — waiting for its certificate" in page
  assert "mealie.example.com</b>" not in page

  access_page = admin.get("/admin/apps/wiki.example.com").text
  assert "the relay, for home.example.com" in access_page
  assert "Open to direct connections, source cloudflare." in access_page
  assert "the relay, for wiki.example.com: wiki.example.com has no CAA" in access_page
  assert "the relay, for home.example.com: waiting for its certificate" in access_page

  fake_frontend.relay |= {"connected": True, "since": "2026-12-15T09:58:00Z"}
  asyncio.run(gateway.sync_frontend())
  page = admin.get("/admin/settings").text
  assert "connected" in page and "2026-12-15T09:58:00Z" not in page
  fake_frontend.relay["names"] = fake_frontend.relay["names"][:1]
  fake_dns.caa = {"example.com": [good]}
  fake_dns.web = {"home.example.com": ["203.0.113.7"]}
  fake_frontend.certificates = [
    {"name": n, "ready": True, "issuer": "CA", "not_after": "2027-03-01", "error": ""}
    for n in ("example.com", "*.example.com")
  ]
  look(gateway)
  assert len(fake_frontend.config["relay"]["names"]) == 3
  page = admin.get("/admin/settings").text
  assert 'status ok" title="Until 2027-03-01"><span class="mark"></span>Ready' in page
  assert 'status ok"><span class="mark"></span>Present' in page
  assert "203.0.113.7</div>" in page and "No address" in page
  assert '<span class="mark"></span>Relay connected' in page
  assert 'data-open="caa-example.com">View</button>' in page
  assert '<dialog id="caa-example.com"' in page
  assert "mealie.example.com — " not in page
  fake_frontend.relay |= {"connected": False, "error": ""}
  asyncio.run(gateway.sync_frontend())
  page = admin.get("/admin/settings").text
  assert '<span class="mark"></span>Relay connecting</span>' in page
  assert "not connected" not in page

  # No account yet: no record to show, and no name the relay may carry.
  fake_frontend.acme_account = ""
  fake_frontend.relay |= {"error": "wrong relay key", "names": []}
  look(gateway)
  assert fake_frontend.config["relay"]["names"] == []
  page = admin.get("/admin/settings").text
  assert "Waiting for the gateway's ACME account" in page
  assert "mealie.example.com — the gateway has no account with its CA yet" in page
  fake_frontend.acme_account = account
  fake_frontend.relay["names"] = [
    {"name": "mealie.example.com", "certificate": "ready", "relay": "pending"}
  ]
  look(gateway)
  access_page = admin.get(f"/admin/apps/{MEALIE_HOST}").text
  assert "mealie.example.com: not connected: wrong relay key" in access_page
  fake_frontend.relay["address"] = "old.test:4443"
  asyncio.run(gateway.sync_frontend())
  page = admin.get("/admin/settings").text
  assert "wrong relay key" not in page and "has not said how the relay" in page

  fake_frontend.relay |= {"address": "192.0.2.1:4443", "error": "no app has it on"}
  for app in ("mealie", "wiki"):
    set_network(
      gateway.policy,
      f"net.klso.{app}",
      f"{app}.example.com",
      scope="internet",
      grant=None,
    )
  look(gateway)
  page = admin.get("/admin/settings").text
  assert "Nothing is offered to the relay" in page
  assert "not connected" in page


@pytest.mark.parametrize(
  "certificate, caa, relay, problem",
  [
    ("ready", "ok", "accepted", ""),
    ("waiting", "ok", "pending", "waiting for its certificate"),
    ("rate limited", "ok", "pending", "no certificate: rate limited"),
    ("ready", "not checked yet", "pending", "its CAA record is not checked yet"),
    ("ready", "add a CAA record", "pending", "add a CAA record"),
    ("ready", "ok", "not in the relay's domains", "not in the relay's domains"),
  ],
)
def test_a_relayed_name_says_what_keeps_it_from_visitors(
  certificate, caa, relay, problem
):
  name = {"name": "a", "certificate": certificate, "caa": caa, "relay": relay}
  assert gw_admin._relay_problem(name) == problem


def test_route_access_upgrade_and_restart(tmp_path):
  path = tmp_path / "gw.db"
  backend = get_backend(f"sqlite:///{path}")
  before = read_migrations(str(db.MIGRATIONS)).filter(lambda m: m.id < "0019")
  with backend.lock():
    backend.apply_migrations(backend.to_apply(before))
  app = "net.klso.mealie"
  with sqlite3.connect(path) as conn:
    for sub in ("mealie", "kiosk-mealie"):
      conn.execute(
        "INSERT INTO routes(subdomain,app,domain,address,port,scheme) VALUES (?,?, 'example.com','127.0.0.1',41003,'http')",
        (sub, app),
      )
    conn.execute(
      "INSERT INTO access(app,auth,paused,internet,internet_open) VALUES (?,1,1,1,1)",
      (app,),
    )
  db.migrate(path)
  store = db.Store(path, "test-totp-key")
  store.put_domain("example.com", "")
  kiosk = "kiosk-mealie.example.com"
  original = db.Access(paused=True)
  # Because a route had internet=1 before 0023, Internet stays on after upgrade.
  assert not store.settings.get("internet_off")
  assert (
    store.route_settings(app, MEALIE_HOST)
    == store.route_settings(app, kiosk)
    == original
  )
  store.set_paused(app, kiosk, False)
  store.delete_route("kiosk-mealie.example.com")
  store.connect()
  assert store.route_settings(app, MEALIE_HOST) == original
  assert store.route_settings(app, kiosk) == original._replace(paused=False)
  assert anyone_grants(store, "another.app", kiosk) == {}
  assert anyone_grants(store, app, "new-mealie.example.com") == {}


def test_disabling_protection_only_ends_that_hosts_sign_ins(gateway):
  uid = setup_mealie(gateway)
  store = gateway.store
  app = "net.klso.mealie"
  kiosk = "kiosk-mealie.example.com"
  _, sid = store.new_visitor_session("10.0.0.9", "", uid)
  links = {}
  for host, route in [(MEALIE_HOST, "main"), (kiosk, "kiosk")]:
    store.set_paused(app, host, True)
    links[host] = store.link_host(sid, app, host)
    store.make_app_session(sid, app, host, route)
  store.end_host_links(app, kiosk, uid)
  assert store.host_link(links[kiosk]) is None
  assert store.app_session(sid, app, kiosk) is None
  assert store.route_settings(app, kiosk).paused
  assert store.host_link(links[MEALIE_HOST])
  assert store.app_session(sid, app, MEALIE_HOST)
  assert store.route_settings(app, MEALIE_HOST).paused
  assert grants_of(store, uid)


def test_remove_one_token_route_keeps_siblings_and_grants(gateway, admin):
  store = gateway.store
  uid = setup_mealie(gateway)
  app = "net.klso.mealie"
  for sub in ("kiosk", "staff"):
    store.put_route(
      f"{sub}.example.com",
      app,
      "example.com",
      "10.0.0.2",
      8080,
      "http",
      None,
      "external",
      sub,
    )
    page = check_page(admin, f"/admin/apps/{sub}.example.com").text
    assert "/admin/routes/delete" in page
  assert (
    "/admin/routes/delete" not in check_page(admin, f"/admin/apps/{MEALIE_HOST}").text
  )
  url = "/admin/routes/delete"
  for data in (
    {"app": app},
    {"app": "other", "host": "staff.example.com"},
    {"app": app, "host": MEALIE_HOST},
  ):
    assert admin.post(url, data=data).status_code == 400
  assert (
    admin.post(url, data={"app": app, "host": "staff.example.com"}).status_code == 303
  )
  assert store.route("staff.example.com") is None
  assert store.route("mealie.example.com") and store.route("kiosk.example.com")
  assert grants_of(store, uid)


def test_status_relay_summary_and_connection_ceiling(gateway, admin, fake_frontend):
  gateway.store.set_setting("relay_address", "192.0.2.1:4443")
  gateway.store.set_setting("relay_limit", "10")
  fake_frontend.relay = {
    "address": "192.0.2.1:4443",
    "connected": True,
    "seen_from": "203.0.113.80",
    "slots": 8,
    "active": 3,
  }
  asyncio.run(gateway.sync_frontend())
  page = check_page(admin, "/admin/status").text
  assert '<span class="mark"></span>online' in page and "192.0.2.1:4443" in page
  assert "203.0.113.80" in page and "3 of 8 connections open" in page
  fake_frontend.relay["connected"] = False
  asyncio.run(gateway.sync_frontend())
  page = admin.get("/admin/status/now").text
  assert '<span class="mark"></span>connecting' in page
  assert "203.0.113.80" not in page
  assert (
    "immediately disconnects"
    in admin.post(
      "/admin/status/network/preview", data={"network": "lan", "off": 1}
    ).json()["nothing"]
  )


def test_failed_lockdown_lift_stays_on_status(gateway, admin, fake_frontend):
  add_mealie(gateway)
  gateway.lockdowns.count("net.klso.mealie", throttle.LOCKDOWN_AT)
  asyncio.run(gateway.push())
  fake_frontend.down = True
  result = admin.post("/admin/lockdowns/lift", data={"key": "net.klso.mealie"})
  assert result.status_code == 502
  assert "did not answer" in result.text and 'id="status-now"' in result.text


def test_network_switches_close_every_way_in_and_say_so(gateway, admin, fake_frontend):
  add_mealie(gateway)
  set_network(gateway.policy, "net.klso.mealie", MEALIE_HOST, scope="any", grant="pass")
  admin.post("/admin/settings/relay", data={"address": "192.0.2.1:4443"})
  assert not fake_frontend.config["internet_off"]
  assert not fake_frontend.config["local_off"]
  assert any(h["internet"] for h in fake_frontend.config["hosts"])

  assert (
    admin.post(
      "/admin/status/network", data={"network": "internet", "off": "1"}
    ).status_code
    == 303
  )
  off = check_page(admin, "/admin/status")
  assert re.search(r"<div>\s*Off\s*</div>", off.text) and "1 route active" in off.text
  assert "Internet is enabled but no grants provide access" not in off.text
  assert "Internet · Off" in check_page(admin, "/admin/apps").text
  assert fake_frontend.config["internet_off"]
  assert not any(h["internet"] for h in fake_frontend.config["hosts"])
  assert "Enable access from Internet" in off.text and "not offered yet" not in off.text
  assert 'aria-checked="false" aria-label="Internet access"' in off.text

  assert (
    admin.post("/admin/status/network", data={"network": "lan", "off": "1"}).status_code
    == 303
  )
  both_off = admin.get("/admin/status/now")
  assert "0 routes active" in both_off.text
  assert fake_frontend.config["local_off"]
  assert "Enable access from Local" in both_off.text

  assert (
    admin.post(
      "/admin/status/network", data={"network": "bogus", "off": "1"}
    ).status_code
    == 400
  )

  admin.post("/admin/status/network", data={"network": "internet", "off": "0"})
  admin.post("/admin/status/network", data={"network": "lan", "off": "0"})
  back = admin.get("/admin/status/now").text
  assert "1 route active" in back and "Enable access from" not in back
  assert not fake_frontend.config["internet_off"]
  assert not fake_frontend.config["local_off"]
  assert any(h["internet"] for h in fake_frontend.config["hosts"])


def test_fresh_database_starts_with_internet_off(tmp_path):
  path = tmp_path / "fresh.db"
  db.migrate(path)
  store = db.Store(path, "test-totp-key")
  try:
    assert store.settings.get("internet_off") == "1"
    assert not store.settings.get("local_off")
  finally:
    store.close()


def test_the_connection_limit_is_set_with_the_relay(gateway, admin, fake_frontend):
  def set_to(limit):
    return admin.post(
      "/admin/settings/relay", data={"address": "192.0.2.1:4443", "limit": limit}
    )

  assert set_to("40").status_code == 303
  assert fake_frontend.config["relay"]["limit"] == 40
  for bad in ("0", "-1", "many", "100000"):
    assert set_to(bad).status_code == 400
    assert fake_frontend.config["relay"]["limit"] == 40
  assert set_to("").status_code == 303 and "limit" not in fake_frontend.config["relay"]


def test_a_rule_being_written_does_not_keep_the_admin_signed_in(gateway, admin):
  def session():
    return gateway.store.q("SELECT last_seen FROM admin_sessions")[0][0]

  gateway.store.q("UPDATE admin_sessions SET last_seen = last_seen - 3600")
  before = session()
  assert admin.post("/admin/rules/test", data={}).status_code == 200
  assert session() == before
  admin.get("/admin/rules")
  assert session() > before
  gateway.store.end_admin_sessions()
  assert admin.post("/admin/rules/test", data={}).status_code == 401


def test_the_manual_names_the_buttons_that_exist(admin):
  manual = check_page(admin, "/admin/manual").text
  status = admin.get("/admin/status").text
  assert "/admin/status" in manual and "Disable access from Internet" in status
  assert "Take connections again" not in manual and "press New rule" not in manual


def test_a_second_domain_serves_nothing_and_goes_only_when_unused(
  gateway, admin, api, fake_frontend
):
  add_mealie(gateway)

  def domains():
    return [d["name"] for d in fake_frontend.config["domains"]]

  refused = admin.post("/admin/domains/token", data={})
  assert refused.status_code == 400 and "needs a Cloudflare API token" in refused.text
  # Only a self-signed gateway takes a domain by its name alone.
  assert admin.post("/admin/domains", data={"name": "other.org"}).status_code == 400
  add_domain(gateway, "other.org", "tok-2")
  assert domains() == ["example.com", "other.org"]
  assert fake_frontend.config["domains"][1]["dns_token"] == "tok-2"
  assert fake_frontend.config["auth_host"] == "home.example.com"
  assert "tok-2" not in admin.get("/admin/settings").text

  payload = {
    "app": "net.klso.mealie",
    "domain": "other.org",
    "address": "127.0.0.1",
    "port": 41003,
    "sign_in": MEALIE_SIGN_IN,
  }
  assert api.put("/api/routes/mealie.other.org", json=payload).status_code == 400
  form = {
    "subdomain": "nas",
    "domain": "other.org",
    "address": "10.0.0.2",
    "port": "80",
  }
  assert admin.post("/admin/routes", data=form).status_code == 400

  def remove(name):
    return admin.post("/admin/domains/delete", data={"name": name})

  assert remove("other.org").status_code == 303 and domains() == ["example.com"]


def add_domain(gateway, name, token="t"):
  """A domain whose certificate is ready, as Add domain leaves it."""
  gateway.store.put_domain(name, token)
  asyncio.run(gateway.push())


def choose(gateway, name):
  """What a restart does after sign_in_domain changes in kelso config."""
  gateway.config.sign_in_domain = name
  gateway.store.choose_sign_in_domain(name)
  asyncio.run(gateway.push())


def test_changing_the_sign_in_domain_never_opens_a_host_to_the_internet(
  gateway, admin, fake_frontend
):
  store = gateway.store
  add_mealie(gateway)
  set_network(
    gateway.policy, "net.klso.mealie", MEALIE_HOST, scope="internet", grant="pass"
  )
  add_domain(gateway, "other.org")
  admin.post("/admin/sources", data=SOURCE)

  choose(gateway, "other.org")
  assert gateway.auth_host == fake_frontend.config["auth_host"] == "home.other.org"
  [connector] = fake_frontend.config["connectors"]
  assert connector["server_name"].endswith(".other.org")
  assert not store.signs_in(MEALIE_HOST)
  [host] = fake_frontend.config["hosts"]
  assert host["blocked"] and not host["internet"]
  said = check_page(admin, "/admin/apps").text
  assert "Not on the sign-in domain, so it serves no one." in said
  assert f'aria-label="{MEALIE_HOST}: warning"' in admin.get("/admin/apps").text
  blocked = check_page(admin, f"/admin/apps/{MEALIE_HOST}").text
  assert "outside the sign-in domain" in blocked and "Give access" not in blocked
  # What was kept for the host returns with its domain, here the first added.
  choose(gateway, "")
  assert store.signs_in(MEALIE_HOST)
  assert "Not on the sign-in domain" not in admin.get("/admin/apps").text


def test_a_sign_in_domain_that_cannot_work_says_why(gateway, admin):
  store = gateway.store

  def told(problem):
    return all(problem in admin.get(f"/admin/{p}").text for p in ("settings", "status"))

  choose(gateway, "other.org")
  assert gateway.auth_host == store.sign_in_domain == ""
  assert told("sets sign_in_domain to other.org, which is not one of")
  store.put_domain("home.other.org", "t")
  add_domain(gateway, "other.org")
  assert gateway.auth_host == "home.other.org"
  assert told("home.other.org, is also one of")
  store.delete_domain("home.other.org")
  store.put_route("home.other.org", "other", "other.org", "x", 1, "http", None, "kelso")
  assert told("home.other.org is the sign-in host, so it does not reach")
  store.delete_route("home.other.org")
  assert gateway.sign_in_problem == ""


def test_a_gateway_with_no_domain_serves_its_admin_page_and_nothing_else(
  gateway, admin, api, fake_frontend
):
  def remove(name):
    return admin.post("/admin/domains/delete", data={"name": name})

  add_domain(gateway, "other.org")
  refused = remove("example.com")
  assert "example.com is the sign-in domain. Set sign_in_domain" in refused.text
  assert remove("other.org").status_code == remove("example.com").status_code == 303
  assert gateway.auth_host == "" and gateway.store.sign_in_domain == ""
  assert (
    fake_frontend.config["domains"] == [] and fake_frontend.config["auth_host"] == ""
  )
  for page in (
    "status",
    "live",
    "rules",
    "apps",
    "routes/new",
    "settings",
  ):
    check_page(admin, f"/admin/{page}")
  assert "No domain yet, so nothing is served" in admin.get("/admin/settings").text
  payload = {"app": "net.klso.x", "domain": "example.com", "address": "x", "port": 1}
  refused = api.put("/api/routes/x.example.com", json=payload)
  assert (
    refused.status_code == 400 and "Add it on the gateway's Settings" in refused.text
  )
  form = {"subdomain": "nas", "address": "10.0.0.2", "port": "80"}
  assert admin.post("/admin/routes", data=form).status_code == 400
  # The first domain added provides sign-in.
  add_domain(gateway, "first.org")
  assert gateway.auth_host == "home.first.org"


def _hosts(fake_frontend):
  return {h["host"]: h for h in fake_frontend.config["hosts"]}


def test_no_change_of_domains_opens_a_protected_host_to_the_internet(
  gateway, admin, api, fake_frontend
):
  store = gateway.store
  app = "net.klso.mealie"
  add_mealie(gateway)
  set_network(gateway.policy, app, MEALIE_HOST, scope="internet", grant="pass")
  asyncio.run(gateway.push())
  assert (
    _hosts(fake_frontend)[MEALIE_HOST] | {"blocked": False, "internet": True}
    == (_hosts(fake_frontend)[MEALIE_HOST])
  )

  # The sign-in domain changes while the app is stopped: kelso took its route
  # away, and what was kept for it stays.
  store.delete_route(MEALIE_HOST)
  store.put_domain("other.org", "t")
  choose(gateway, "other.org")
  add_mealie(gateway)
  asyncio.run(gateway.push())
  host = _hosts(fake_frontend)[MEALIE_HOST]
  assert host["blocked"] and not host["internet"]

  assert not gateway.policy.browses(app, MEALIE_HOST, network=Network.LAN)
  assert not gateway.policy.browses(app, MEALIE_HOST, network=Network.INTERNET)


def test_a_domain_under_another_takes_no_route_from_it(
  gateway, admin, api, fake_frontend
):
  store = gateway.store

  fake_frontend.acme_account = ACME_ACCOUNT
  look(gateway)

  def add(name):
    return set_up_domain(admin, "example.com", name.removesuffix(".example.com"))

  def put(host, domain):
    payload = {"app": "net.klso.x", "domain": domain, "address": "x", "port": 1}
    return api.put(f"/api/routes/{host}", json=payload)

  assert put("a.lab.example.com", "example.com").status_code == 200
  assert put("lab.example.com", "example.com").status_code == 200
  for name in ("lab.example.com", "a.lab.example.com"):
    refused = add(name)
    assert refused.status_code == 400 and "already routed under another" in refused.text
  assert store.domain_of("a.lab.example.com") == "example.com"
  # The sign-in host's name cannot be a domain: every host under it would
  # then be outside the sign-in domain for the frontend.
  refused = add("home.example.com")
  assert refused.status_code == 400 and "the sign-in host" in refused.text

  for host in ("a.lab.example.com", "lab.example.com"):
    assert api.delete(f"/api/routes/{host}").status_code == 200
  assert add("lab.example.com").is_redirect
  # A route added under it while its certificate is ordered keeps its domain.
  assert put("a.lab.example.com", "example.com").status_code == 200
  ready = {"name": "*.lab.example.com", "ready": True, "not_after": "", "error": ""}
  fake_frontend.certificates = [ready]
  asyncio.run(gateway.sync_frontend())
  assert "lab.example.com" not in store.domains
  assert "routed under another domain meanwhile" in admin.get("/admin/settings").text
  assert api.delete("/api/routes/a.lab.example.com").status_code == 200
  assert add("lab.example.com").is_redirect
  asyncio.run(gateway.sync_frontend())
  assert store.domain_of("lab.example.com") == "lab.example.com"
  refused = put("a.lab.example.com", "example.com")
  assert refused.status_code == 400 and "is under lab.example.com" in refused.text
  form = {
    "domain": "example.com",
    "subdomain": "lab",
    "address": "10.0.0.2",
    "port": "80",
  }
  refused = admin.post("/admin/routes", data=form)
  assert refused.status_code == 400 and "is under lab.example.com" in refused.text
  assert put("a.lab.example.com", "lab.example.com").status_code == 400
  store.put_route(
    "a.lab.example.com", "other", "lab.example.com", "x", 1, "http", None, "kelso"
  )
  asyncio.run(gateway.push())
  assert _hosts(fake_frontend)["a.lab.example.com"]["blocked"]
  refused = admin.post("/admin/domains/delete", data={"name": "lab.example.com"})
  assert "still has routes: a.lab.example.com" in refused.text


def test_a_new_domain_is_looked_up_once_and_says_so_until_then(
  gateway, admin, fake_dns
):
  add_domain(gateway, "other.org")
  page = admin.get("/admin/settings").text
  assert "Not looked up yet" in page and "No address" not in page
  fake_dns.asked.clear()

  async def both():
    await asyncio.gather(gateway.look_up(), gateway.look_up())

  # The gateway's two loops both look as it starts.
  asyncio.run(both())
  assert len(fake_dns.asked) == len(set(fake_dns.asked))
  assert "No address" in admin.get("/admin/settings").text


def test_a_new_sign_in_domain_signs_every_browser_out(gateway, admin):
  uid = setup_mealie(gateway)
  store = gateway.store
  token, sid = store.new_visitor_session("10.0.0.9", "", uid)
  store.link_host(sid, "net.klso.mealie", MEALIE_HOST)
  store.make_app_session(sid, "net.klso.mealie", MEALIE_HOST, "main")
  add_domain(gateway, "other.org")
  assert store.visitor_session(token)

  # Restarting with the same domain signs nobody out.
  choose(gateway, "")
  choose(gateway, "example.com")
  assert store.visitor_session(token)
  choose(gateway, "other.org")
  assert not store.visitor_sessions() and not store.q("SELECT 1 FROM host_links")
  assert [
    row["visitor_session_id"] for row in store.q("SELECT * FROM app_sessions")
  ] == [None]
  # The old cookie does not work again when the domain comes back.
  choose(gateway, "example.com")
  assert store.visitor_session(token) is None

  token, _ = store.new_visitor_session("10.0.0.9", "", uid)
  store.delete_domain("other.org")
  store.delete_domain("example.com")
  store.put_domain("example.com", "t")
  assert store.sign_in_domain == "example.com"
  assert store.visitor_session(token) is None


def test_pages_name_the_sign_in_domain_not_every_domain(gateway, admin, visitor):
  uid = setup_mealie(gateway)
  add_domain(gateway, "other.org")
  for page in ("/admin/domain-accounts", f"/admin/domain-accounts/{uid}"):
    text = check_page(admin, page).text
    assert "@example.com<" in text and "@example.com, other.org" not in text
  gateway.store.delete_domain("other.org")
  gateway.store.delete_domain("example.com")
  text = check_page(admin, "/admin/domain-accounts").text
  assert "@No domain yet" not in text and "nobody can sign in" in text
  assert "sign-in host" not in check_page(admin, "/admin/apps").text
  refused = admin.post("/admin/sources", data=SOURCE)
  assert refused.status_code == 400 and "Add a domain first" in refused.text
  assert not gateway.store.sources()
  # With no sign-in host, no host name is it: not even a missing one.
  assert visitor.get("/sign-in").status_code == 404


def test_a_domains_certificates_are_summed_up_once():
  summary = gw_admin._certificate_summary
  ready = {"ready": True, "error": "", "not_after": "2027-03-01T00:00:00Z"}
  sooner = ready | {"not_after": "2027-02-01T00:00:00Z"}
  assert summary({"example.com": ready, "*.example.com": sooner}) == {
    "state": "ready",
    "waiting": [],
    "problems": [],
    "until": "2027-02-01T00:00:00Z",
  }
  nested = summary(
    {
      "example.com": ready,
      "*.example.com": ready | {"error": "rate limited"},
      "*.media.example.com": {"ready": False, "error": "no such zone"},
      "*.tv.example.com": {},
    }
  )
  assert nested["state"] == "failed" and nested["waiting"] == ["*.tv.example.com"]
  assert nested["problems"] == [
    ("*.example.com", "renewal failed: rate limited"),
    ("*.media.example.com", "no such zone"),
  ]
  assert summary({"example.com": {}, "*.example.com": ready})["state"] == "waiting"


def test_connectors_sit_under_the_sign_in_domain_whatever_the_sign_in_host(gateway):
  doc = frontend.config_document(
    gateway.policy.hosts,
    {},
    gateway.store.domains,
    "example.com",
    "auth.home.example.com",
    {},
    [SOURCE | {"label": "kabc"}],
    [],
    {},
  )
  assert doc["connectors"][0]["server_name"] == "kabc.example.com"


def access_rows(admin, who):
  page = check_page(admin, f"/admin/domain-accounts/{who}").text
  assert "<td>Grant " not in page
  found = re.findall(
    r'<td><b>([^<]+)</b><span class="sub">([^<]+)</span></td>\s*'
    r'<td>([^<]+)</td>\s*<td data-label="[^"]+">(.*?)</td>',
    page,
  )
  return [
    (app, host, net, re.sub(r"<[^>]+>", "", val)) for app, host, net, val in found
  ]


def test_all_grants_lists_each_saved_grant_once(gateway, admin):
  assert "No grants yet." in check_page(admin, "/admin/grants").text
  uid = setup_mealie(gateway)
  body = grant_body(MEALIE_HOST, uid, level="user") | {"app_account": "steve"}
  assert admin.post("/api/grants", json=body).status_code == 201
  assert admin.post("/api/grants", json=grant_body(MEALIE_HOST)).status_code == 201

  def table():
    page = check_page(admin, "/admin/grants").text
    assert 'href="/admin/grants" aria-current="page"' in page
    assert '<details class="side-section side-advanced" open>' in page
    assert len(re.findall(r'data-grant-remove="\d+"', page)) == len(
      list(gateway.store.grants())
    )
    return page.split('<table class="all-grants">')[1].split("</table>")[0]

  rows = table()
  assert rows.count('data-state="warning"') == 1
  assert rows.count(f'href="/admin/domain-accounts/{uid}"') == 2
  assert 'href="/admin/domain-accounts/anyone"' in rows
  assert rows.count(f'href="/admin/apps/{MEALIE_HOST}"') == 3
  assert "family" in rows and "steve" in rows
  assert rows.count('data-label="Access">Browser</td>') == 2
  assert rows.count('data-label="Access">Browser and app clients</td>') == 1
  assert "Remove access</button>" not in admin.get("/admin/grants").text
  gateway.store.set_active(uid, False)
  assert table().count("This account is deactivated.") >= 2
  gateway.store.delete_route(MEALIE_HOST)
  rows = table()
  assert rows.count('data-state="alert"') == 3
  assert 'title="Edit grant"' not in rows and rows.count('title="Remove grant"') == 3
  assert f'href="/admin/apps/{MEALIE_HOST}"' not in rows


def test_account_and_group_access_tables(gateway, admin):
  uid = setup_mealie(gateway)
  url = f"/admin/domain-accounts/{uid}"
  mine = ("Mealie", MEALIE_HOST, "Local and internet", "family")
  body = grant_body(MEALIE_HOST, uid, level="user") | {"app_account": "steve"}
  saved = admin.post("/api/grants", json=body)
  assert saved.status_code == 201
  local = ("Mealie", MEALIE_HOST, "Local network", "steve")
  assert sorted(access_rows(admin, uid)) == [mine, local]
  page = admin.get(url).text
  assert page.count('id="status-details"') == 1
  assert page.count('<button type="button" class="link status-button"') >= 2
  assert admin.delete(f"/api/grants/{saved.json()['id']}").status_code == 200

  # Anyone's are edited on its own page, and only read on an account's.
  redeclare(gateway.store, MEALIE_HOST, MEALIE_SIGN_IN | {"open_paths": ["/api/info"]})
  for scope, level in (("lan", "pass"), ("internet", "api")):
    sent = grant_body(MEALIE_HOST, scope=scope, level=level)
    assert admin.post("/api/grants", json=sent).status_code == 201
  anyone = [
    ("Mealie", MEALIE_HOST, "Internet", "App clients only"),
    ("Mealie", MEALIE_HOST, "Local network", "Browser and app clients"),
  ]
  assert 'data-label="Access">App clients only</td>' in admin.get("/admin/grants").text
  assert access_rows(admin, "anyone") == anyone
  assert access_rows(admin, uid) == [mine, *anyone]
  assert "Account Access" in page and "Group Access" in admin.get(url).text
  assert check_page(admin, url).text.count('title="Edit grant"') == 1
  for path in ("/admin/apps", "/admin/status"):
    assert "data-grant" not in check_page(admin, path).text


@pytest.mark.parametrize(
  "person,anyone,locked",
  [
    (False, "pass", False),
    (False, "api", False),
    (True, "pass", False),
    (True, "api", True),
    (True, None, True),
  ],
)
def test_domain_lockdown_only_marks_routes_requiring_sign_in(
  gateway, admin, person, anyone, locked
):
  if person:
    setup_mealie(gateway)
  else:
    add_mealie(gateway)
  redeclare(gateway.store, MEALIE_HOST, MEALIE_SIGN_IN | {"open_paths": ["/api/info"]})
  set_network(
    gateway.policy, "net.klso.mealie", MEALIE_HOST, scope="internet", grant=anyone
  )
  gateway.lockdowns.count(throttle.SIGN_IN, throttle.LOCKDOWN_AT)
  assert ("Locked down" in admin.get("/admin/apps").text) == locked
  detail = admin.get(f"/admin/apps/{MEALIE_HOST}").text
  assert ("Domain account sign-in is locked down." in detail) == locked


def test_live_access_accounts_for_both_networks(gateway, admin):
  add_mealie(gateway)
  app = "net.klso.mealie"

  def state():
    rows = admin.get("/admin/live/requests").json()["routes"]
    return next(r["state"] for r in rows if r["host"] == MEALIE_HOST)

  assert state() == "Closed"
  set_network(gateway.policy, app, MEALIE_HOST, scope="internet", grant="pass")
  assert state() == "Open"
  gateway.store.set_setting("internet_off", "1")
  assert state() == "Closed"
  gateway.store.set_setting("internet_off", "")
  assert state() == "Open"
  gateway.store.set_paused(app, MEALIE_HOST, True)
  assert state() == "Paused"


def test_a_secondary_route_is_not_waiting_for_the_relay(gateway, admin):
  store = gateway.store
  store.put_domain("other.org", "t")
  store.put_route(
    "old.other.org", "test.app", "other.org", "localhost", 8100, "http", {}, "kelso"
  )
  store.set_setting("relay_address", "192.0.2.1:43010")
  page = check_page(admin, "/admin/apps/old.other.org").text
  assert "old.other.org" in page and "not offered yet" not in page
  # It cannot be served at all, so missing grants are not what is wrong.
  for path in ("/admin/apps/old.other.org", "/admin/apps"):
    assert "No grants on any network" not in check_page(admin, path).text
  [host] = gateway._desired()["hosts"]
  assert host["blocked"] and not host["internet"]


def preview(admin, path, **form):
  """What the change would do, in words, a line for each part."""
  return in_words(admin.post(path + "/preview", data=form).json())


def test_a_change_says_what_it_does_before_it_is_saved(gateway, admin):
  uid = setup_mealie(gateway)
  store, app = gateway.store, "net.klso.mealie"
  host = {"app": app, "host": MEALIE_HOST}
  [mine] = grants_of(store, uid)

  # A grant for one network says nothing of the other.
  grant_account(gateway.policy, app, MEALIE_HOST, uid, None, scope="lan")
  local = grants_of(store, uid)[1]
  said = grant_test(admin, "delete", local["id"])
  assert "Local Unchanged: kitchen" in said and "Internet" not in said
  revoke_account(gateway.policy, app, MEALIE_HOST, uid, scope="lan")

  # When Internet is turned off, the internet part waits and says so.
  store.set_setting("internet_off", "1")
  said = grant_test(admin, "delete", mine["id"])
  assert "Local No more access: kitchen" in said
  assert "Internet once Internet access is enabled No more access: kitchen" in said
  store.set_setting("internet_off", "")
  set_network(gateway.policy, app, MEALIE_HOST, scope="any", grant="pass")
  said = grant_test(admin, "delete", mine["id"])
  assert (
    "Less access: kitchen Sign in as family (own grant) → Normal (through Anyone)"
    in said
  )
  assert "Who can connect then: Anyone" in said

  store.set_setting("internet_off", "1")
  assert "New access: Anyone" in preview(
    admin, "/admin/status/network", network="internet", off=0
  )
  store.set_setting("local_off", "1")
  assert "New access: Anyone" in preview(
    admin, "/admin/status/network", network="lan", off=0
  )
  store.set_setting("local_off", "")
  store.set_setting("internet_off", "")
  said = preview(admin, "/admin/routes/paused", **host, paused=1)
  assert said.count("No more access: Anyone") == 2 and "No one (paused)" in said

  # Opened to app clients alone, it lists what they reach.
  redeclare(store, MEALIE_HOST, MEALIE_SIGN_IN | {"open_paths": ["/api/info"]})
  set_network(gateway.policy, app, MEALIE_HOST, scope="any", grant="api")
  store.set_setting("internet_off", "1")
  said = preview(admin, "/admin/status/network", network="internet", off=0)
  assert "1 public endpoint: /api/info" in said
  store.set_setting("internet_off", "")

  # Nothing was saved by asking.
  assert grants_of(store, uid) and not store.route_settings(app, MEALIE_HOST).paused


def test_all_domain_accounts(gateway, admin, fake_frontend):
  add_mealie(gateway, auth=False)
  add_wiki(gateway)
  policy, store = gateway.policy, gateway.store
  app, url = "net.klso.mealie", "/api/grants"
  store.set_setting("internet_off", "")
  body = grant_body(MEALIE_HOST, "all", level="user")
  assert "accounts added or activated later" in grant_test(admin, "create", **body)
  inet = admin.post(url, json=grant_body(MEALIE_HOST, "all", scope="internet"))
  assert inet.status_code == 201

  def offered():
    return next(
      h["internet"] for h in fake_frontend.config["hosts"] if h["host"] == MEALIE_HOST
    )

  assert not offered()
  assert (
    admin.post(
      "/admin/domain-accounts", data={"username": "john", "name": ""}
    ).status_code
    == 303
  )
  uid = store.one("SELECT id FROM domain_accounts WHERE username = 'john'")["id"]
  assert offered()
  assert admin.delete(f"{url}/{inet.json()['id']}").status_code == 200
  assert "Sign in as john" in grant_test(admin, "create", **body)
  assert admin.post(url, json=body | {"app_account": "admin"}).status_code == 400
  wiki = grant_body("wiki.example.com", "all", level="user", app="net.klso.wiki")
  assert admin.post(url, json=wiki).status_code == 400
  saved = admin.post(url, json=body)
  assert saved.status_code == 201 and saved.json()["account"] == "all"
  assert admin.post(url, json=body).status_code == 400
  for path in (
    "/admin/grants",
    "/admin/domain-accounts/all",
    f"/admin/apps/{MEALIE_HOST}",
    f"/admin/domain-accounts/{uid}",
  ):
    page = admin.get(path)
    assert "All domain accounts" in page.text and "Themselves" in page.text

  def name(aid):
    return policy.browses(app, MEALIE_HOST, Network.LAN, aid).app_account

  assert name(None) is None and name(uid) == "john"
  assert policy.browses(app, MEALIE_HOST, Network.INTERNET, uid) is None
  jane = store.add_domain_account("jane", "")
  assert name(jane) == "jane"
  store.set_active(jane, False)
  assert name(jane) is None
  store.set_active(jane, True)
  assert name(jane) == "jane"
  grant_account(policy, app, MEALIE_HOST, uid)
  assert name(uid) == "john"
  grant_account(policy, app, MEALIE_HOST, uid, "chef")
  assert name(uid) == "chef"
  store.set_active(jane, False)
  assert "future accounts will not get this access" in grant_test(
    admin, "delete", saved.json()["id"]
  )
  store.set_active(jane, True)
  assert admin.delete(f"{url}/{saved.json()['id']}").status_code == 200
  assert name(jane) is None and name(uid) == "chef"


def test_editing_a_grant_changes_it_in_place(gateway, admin):
  uid = setup_mealie(gateway)
  add_wiki(gateway)
  [old] = grants_of(gateway.store, uid)
  url, wiki = f"/api/grants/{old['id']}", "wiki.example.com"

  # Another network on the same host: one answer for both halves.
  body = grant_body(MEALIE_HOST, uid, scope="lan")
  said = grant_test(admin, "update", old["id"], **body)
  assert "Local Less access: kitchen" in said and "No more access: kitchen" in said
  assert admin.put(url, json=body).status_code == 200
  mealie = ("Mealie", MEALIE_HOST, "Local network", "Not linked")
  assert access_rows(admin, uid) == [mealie]

  # Another host: what each one loses or gains.
  body = grant_body(wiki, uid, app="net.klso.wiki")
  said = grant_test(admin, "update", old["id"], **body)
  assert said.index("No more access: kitchen") < said.index("New access: kitchen")
  # A refusal leaves the original alone.
  refused = admin.put(url, json=body | {"level": "user", "app_account": "nobody"})
  assert refused.status_code == 400
  assert admin.put("/api/grants/99", json=body).status_code == 404
  assert admin.post("/api/grants", json=body | {"id": 99}).status_code == 422
  assert access_rows(admin, uid) == [mealie]
  moved = admin.put(url, json=body)
  assert moved.status_code == 200 and moved.json()["id"] == old["id"]
  assert access_rows(admin, uid) == [("Wiki", wiki, "Local network", "Not linked")]

  # It stays with whoever it is for, and there is one for each network.
  assert admin.put(url, json=body | {"account": None}).json()["account"] == uid
  again = admin.post("/api/grants", json=body)
  assert again.status_code == 400 and "already a grant" in again.json()["error"]
  listed = admin.get("/api/grants").json()["grants"]
  assert [g["id"] for g in listed] == [old["id"]]


def test_grants_take_the_admins_session_not_a_token(gateway, admin, api):
  add_mealie(gateway)
  body = grant_body(MEALIE_HOST)
  assert api.get("/api/grants").status_code == 401
  # No token's request comes from the admin pages.
  assert api.post("/api/grants", json=body).status_code == 403
  assert admin.get("/api/grants").json() == {"grants": []}


def test_grants_with_no_route_are_shown_and_removed(gateway, admin):
  uid = setup_mealie(gateway)
  store, app = gateway.store, "net.klso.mealie"
  forget = {"app": app, "host": MEALIE_HOST}
  assert "No route now" not in admin.get("/admin/apps").text
  assert admin.post("/admin/routes/forget", data=forget).status_code == 400
  route = store.route(MEALIE_HOST)
  store.delete_route(MEALIE_HOST)
  store.put_route(
    MEALIE_HOST, "org.other", "example.com", "10.0.0.2", 80, "http", {}, "kelso"
  )
  assert "#unrouted" in admin.get("/admin/status/now").text
  page = check_page(admin, "/admin/apps").text
  assert "No route now" in page and "Belongs to" in page and route["app"] in page
  # Its app's grants change nothing for the app that has the hostname now.
  store.put_grant(None, app, MEALIE_HOST, None, "lan", "pass", None)
  revision = store.revisions[MEALIE_HOST]
  # Taken away from the account's page too, though it does nothing now. An
  # editor could only offer it for some other hostname.
  mine = check_page(admin, f"/admin/domain-accounts/{uid}").text
  assert f'data-target="{app}/{MEALIE_HOST}"' not in mine and "Remove grant" in mine
  [gone] = grants_of(store, uid)
  assert "does nothing now" in grant_test(admin, "delete", gone["id"])
  assert admin.delete(f"/api/grants/{gone['id']}").status_code == 200
  assert grants_of(store, uid) == []
  assert "#unrouted" not in admin.get("/admin/status/now").text
  assert admin.post("/admin/routes/forget", data=forget).status_code == 303
  assert "No route now" not in admin.get("/admin/apps").text
  assert store.revisions[MEALIE_HOST] == revision
  set_network(gateway.policy, "org.other", MEALIE_HOST, scope="lan", grant="pass")
  assert store.revisions[MEALIE_HOST] != revision


def test_domain_accounts_count_grants(gateway, admin):
  uid = setup_mealie(gateway)
  set_network(gateway.policy, "net.klso.mealie", MEALIE_HOST, scope="lan", grant="pass")

  def counts():
    page = re.sub(r"<[^>]+>", "", admin.get("/admin/domain-accounts").text)
    return re.findall(r"\d+ grants?\b", page)

  assert counts() == ["1 grant", "0 grants", "1 grant"]
  people, groups = check_page(admin, "/admin/domain-accounts").text.split("Groups</h2>")
  assert f'data-href="/admin/domain-accounts/{uid}"' in people
  assert "/admin/domain-accounts/anyone" not in people
  assert groups.count("<tr data-href=") == 2
  assert '<a href="/admin/domain-accounts/anyone">Anyone</a>' in groups
  assert "Everyone who connects, signed in or not" in groups
  assert '<span class="mono">1</span> grant</td>' in groups
  apps = check_page(admin, "/admin/apps").text
  assert "By person" not in apps and "App sharing" not in apps
  assert 'href="/admin/routes"' not in apps
  assert f'data-href="/admin/apps/{MEALIE_HOST}"' in apps
  assert "<strong>Anyone</strong>" in apps and "1 user" in apps
  assert admin.get("/admin/apps/missing.example.com").status_code == 404
  detail = check_page(admin, f"/admin/apps/{MEALIE_HOST}").text
  assert 'data-target="net.klso.mealie/mealie.example.com"' in detail
  assert "Account Access" in detail and "Group Access" in detail
  assert f'href="/admin/domain-accounts/{uid}">kitchen</a>' in detail
  assert '<td data-label="Linked account">family</td>' in detail
  assert 'name="lan"' in detail and 'name="internet"' in detail
  assert 'data-person="anyone"' in detail and f'data-person="{uid}"' in detail
  assert 'name="detail" value="1"' in detail
  for account in (None, uid):
    more = Grant("net.klso.mealie", MEALIE_HOST, account, db.Scope.INTERNET, Level.PASS)
    gateway.policy.create(more)
  assert counts() == ["2 grants", "0 grants", "2 grants"]


def test_simple_preview_requires_immediate_access(gateway, admin):
  uid = setup_mealie(gateway)
  add_wiki(gateway, auth=True)
  query = dict(op="create", app="net.klso.wiki", host="wiki.example.com", account=uid)

  def summary(**changes):
    response = admin.get("/admin/grants/test", params=query | changes)
    [preview] = response.json()["previews"]
    return preview["summary"]

  assert summary(app_account="ignored") == (
    "kitchen can open wiki.example.com on the local network and over the internet. "
    "They’ll still need to sign in if the app asks."
  )
  assert "kitchen can open wiki.example.com over the local network" in summary(
    scope="lan"
  )
  revoke_account(gateway.policy, "net.klso.mealie", MEALIE_HOST, uid)
  linked = summary(
    app="net.klso.mealie", host=MEALIE_HOST, level="user", app_account="family"
  )
  assert "kitchen can open mealie.example.com" in linked
  assert "signed in to “family” without its password" in linked
  gateway.store.set_setting("internet_off", "1")
  assert not summary()


def test_only_a_routed_host_tells_the_frontend_of_a_change(gateway, admin):
  uid = setup_mealie(gateway)
  store, app = gateway.store, "net.klso.mealie"
  before = store.revisions[MEALIE_HOST]
  store.delete_route(MEALIE_HOST)
  # Its open connections end.
  gone = store.revisions[MEALIE_HOST]
  assert gone != before
  store.changed.clear()
  revoke_account(gateway.policy, app, MEALIE_HOST, uid)
  forget = {"app": app, "host": MEALIE_HOST}
  assert admin.post("/admin/routes/forget", data=forget).status_code == 303
  assert store.revisions[MEALIE_HOST] == gone and not store.changed.is_set()
  # Routed again, it starts with a revision of its own.
  add_mealie(gateway)
  assert store.revisions[MEALIE_HOST] != gone


def test_status_links_to_an_app_only_grant_whose_app_has_no_api_now(gateway, admin):
  add_mealie(gateway)
  redeclare(gateway.store, MEALIE_HOST, {"open_paths": ["/api"]})
  set_network(gateway.policy, "net.klso.mealie", MEALIE_HOST, scope="any", grant="api")
  summary = check_page(admin, "/admin/apps").text
  assert summary.count("App clients only") == 2
  assert "giving less" not in admin.get("/admin/status").text
  redeclare(gateway.store, MEALIE_HOST, {})
  page = check_page(admin, "/admin/status").text
  link = '<a href="/admin/domain-accounts/anyone">Anyone</a>'
  assert f"{link} on {MEALIE_HOST}: This route does not declare an API." in page


def test_status_links_to_a_grant_whose_sign_in_is_gone(gateway, admin):
  uid = setup_mealie(gateway)
  assert "giving less" not in admin.get("/admin/status/now").text
  redeclare(gateway.store, MEALIE_HOST, {})
  page = admin.get("/admin/status/now").text
  assert "giving less than saved" in page
  assert f'<a href="/admin/domain-accounts/{uid}">kitchen</a> on {MEALIE_HOST}' in page
  account = admin.get(f"/admin/domain-accounts/{uid}").text
  assert "does not support automatic sign-in" in account
  assert "Link unavailable" in check_page(admin, "/admin/apps").text


def test_status_switches_and_settings_network_ranges(gateway, admin, fake_frontend):
  gateway.config.extra_lan_subnets = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
  uid = setup_mealie(gateway)
  add_wiki(gateway, auth=False)
  asyncio.run(gateway.push())
  assert fake_frontend.config["local_subnets"] == [
    "100.64.0.0/10",
    "fd7a:115c:a1e0::/48",
  ]
  assert _hosts(fake_frontend)[MEALIE_HOST]["internet"] is True
  assert _hosts(fake_frontend)["wiki.example.com"]["internet"] is False

  # Sidebar: Advanced collapsed on Gateway pages, open on Advanced pages.
  apps = check_page(admin, "/admin/apps").text
  assert '<details class="side-section side-advanced">' in apps
  assert "Networks" not in apps and "/admin/access" not in apps
  assert "Group Access" in check_page(admin, f"/admin/apps/{MEALIE_HOST}").text
  status = check_page(admin, "/admin/status").text
  primary, advanced = status.split('<details class="side-section side-advanced">')
  assert 'href="/admin/status" aria-current="page"' in primary
  assert 'href="/admin/live"' in advanced
  for name in ("Local", "Internet"):
    card = status.split(f"<h2>{name} Access</h2>")[1].split("</section>")[0]
    assert card.index('class="card-body"') < card.index('role="switch"')
  assert "2 routes active" in status
  assert (
    'aria-label="Local access"' in status and 'aria-label="Internet access"' in status
  )
  assert "Local Network Ranges" in status
  for network in ("100.64.0.0/10", "fd7a:115c:a1e0::/48", "10.0.0.0/8"):
    assert network in status
  assert "Network Ranges" not in check_page(admin, "/admin/settings").text

  # All toggle controls use switches, and Add grant defaults to Local.
  routes = check_page(admin, "/admin/apps").text
  assert '<th class="switch-col">Enabled</th>' in routes
  assert 'role="switch"' in routes
  accounts = check_page(admin, "/admin/domain-accounts").text
  assert "People" in accounts
  assert '<th class="switch-col">Enabled</th>' in accounts
  assert 'role="switch"' in accounts
  detail = check_page(admin, f"/admin/domain-accounts/{uid}").text
  assert 'class="status-toggle"' in detail and 'role="switch"' in detail
  assert 'data-scope="lan"' in detail

  warning = "Internet is enabled but no grants provide access"
  assert warning not in status
  # Deactivating or deleting the sole Internet-granted account updates offered.
  assert (
    admin.post(f"/admin/domain-accounts/{uid}/active", data={"active": "0"}).status_code
    == 303
  )
  assert _hosts(fake_frontend)[MEALIE_HOST]["internet"] is False
  assert warning in admin.get("/admin/status/now").text
  assert (
    "This account is deactivated."
    in check_page(admin, f"/admin/apps/{MEALIE_HOST}").text
  )
  assert (
    admin.post(f"/admin/domain-accounts/{uid}/active", data={"active": "1"}).status_code
    == 303
  )
  assert _hosts(fake_frontend)[MEALIE_HOST]["internet"] is True
  assert warning not in admin.get("/admin/status/now").text
  assert admin.post(f"/admin/domain-accounts/{uid}/delete").status_code == 303
  assert _hosts(fake_frontend)[MEALIE_HOST]["internet"] is False


def test_admin_app_accounts_queries_kelsod_on_demand(gateway, api, admin):
  # Route API refuses lists_accounts without a sign-in kind.
  refused = api.put(
    "/api/routes/bad.example.com",
    json={
      "app": "net.klso.bad",
      "domain": "example.com",
      "address": "127.0.0.1",
      "port": 41010,
      "sign_in": {"kind": None, "lists_accounts": True, "open_paths": ["/api/"]},
    },
  )
  assert refused.status_code == 400

  # Register a route with dynamic account listing.
  ok = api.put(
    "/api/routes/jelly.example.com",
    json={
      "app": "net.klso.jellyfin",
      "name": "main",
      "domain": "example.com",
      "address": "127.0.0.1",
      "port": 8096,
      "sign_in": {"kind": "session", "lists_accounts": True},
    },
  )
  assert ok.status_code == 200

  # Page renders data-lists-accounts without calling kelsod on load.
  calls = []

  def transport(method, path, payload=None, timeout=5):
    calls.append(payload)
    if payload["do"] == "accounts":
      return {"accounts": ["alice", "bob"]}
    return {}

  gateway.kelsod._transport = transport
  page = check_page(admin, "/admin/apps/jelly.example.com").text
  assert "data-lists-accounts" in page
  assert calls == []

  # Admin endpoint fetches accounts on demand.
  res = admin.get(
    "/admin/grants/accounts",
    params={"app": "net.klso.jellyfin", "host": "jelly.example.com"},
  )
  assert res.status_code == 200 and res.json() == {"accounts": ["alice", "bob"]}
  assert calls == [{"do": "accounts", "app": "net.klso.jellyfin", "route": "main"}]

  # Failure from kelsod returns empty accounts + standard fallback note.
  def failing(method, path, payload=None, timeout=5):
    raise RuntimeError("net.klso.jellyfin is not running")

  gateway.kelsod._transport = failing
  fallback = admin.get(
    "/admin/grants/accounts",
    params={"app": "net.klso.jellyfin", "host": "jelly.example.com"},
  )
  assert fallback.status_code == 200
  assert fallback.json() == {
    "accounts": [],
    "note": "Account list currently not available",
  }

  # Unknown route returns 404.
  assert (
    admin.get(
      "/admin/grants/accounts",
      params={"app": "net.klso.nope", "host": "nope.example.com"},
    ).status_code
    == 404
  )
