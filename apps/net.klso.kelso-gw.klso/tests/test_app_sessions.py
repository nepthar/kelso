import asyncio
import re
import time

import pytest
from conftest import (
  add_account,
  grant_account,
  new_visitor,
  revoke_account,
  set_network,
)
from test_domain_accounts import HEADERS, PASSWORD, post, sign_in
from test_visitor import AUTH, INTERNET, asked, forward_auth, state_cookie
from web import HOME_HINT

STORAGE = "net.klso.demo-login-storage"
HOST = "storage.example.com"
HOST_COOKIE = "__Host-kelso_gw_host"


@pytest.fixture
def kelsod(gateway):
  fake = {"asked": [], "start": {"local_storage": {"k": "v"}, "session": True}}

  def answer(method, path, payload=None, timeout=5):
    fake["asked"].append(payload)
    if payload["do"] == "end":
      if fake.get("end_fails"):
        raise RuntimeError("the app is not running")
      return {}
    return fake["start"]

  gateway.kelsod._transport = answer
  return fake


def add_johnny(gw):
  sign_in = {"kind": "session", "header_names": []}
  gw.store.put_route(
    "storage.example.com",
    STORAGE,
    "example.com",
    "127.0.0.1",
    41006,
    "http",
    sign_in,
    "kelso",
  )
  aid = add_account(gw.store, "johnny", "Johnny", PASSWORD)
  grant_account(gw.policy, STORAGE, HOST, aid, "alice")
  return aid


def link(client, cookie="app=old"):
  start = forward_auth(client, HOST)
  sent = client.post(
    f"{AUTH}/domain-sign-in",
    data=asked(start) | {"username": "johnny", "password": PASSWORD},
    headers=HEADERS,
  )
  assert sent.status_code == 303, sent.text
  return client.get(
    sent.headers["location"], headers={"cookie": f"{cookie}; {state_cookie(start)}"}
  )


def wakes(gw):
  woken = []
  gw.store.set_on_sign_ins_ended(lambda: woken.append(True))
  return woken


def starts(kelsod):
  return [r for r in kelsod["asked"] if r["do"] == "start"]


def ends(kelsod):
  return [r for r in kelsod["asked"] if r["do"] == "end"]


def relink(client, start):
  sent = client.get(start.headers["location"])
  return client.get(sent.headers["location"], headers={"cookie": state_cookie(start)})


def test_a_session_level_app_hands_its_storage_to_the_linked_browser_once(
  gateway, visitor, kelsod
):
  add_johnny(gateway)
  callback = link(visitor)

  assert callback.status_code == 302
  assert callback.headers["location"] == f"https://{HOST}/.kelso/handoff"
  assert callback.headers["clear-site-data"] == '"storage"'
  [request] = starts(kelsod)
  assert request["app_account"] == "alice" and request["origin"] == f"https://{HOST}"
  assert request["accepts"] == ["cookies", "local_storage"]

  token = callback.cookies[HOST_COOKIE]
  stranger = new_visitor(gateway).get(f"https://{HOST}/.kelso/handoff")
  assert stranger.status_code == 302 and stranger.headers["location"] == "/"

  page = visitor.get(
    f"https://{HOST}/.kelso/handoff", headers={"cookie": f"{HOST_COOKIE}={token}"}
  )
  assert page.status_code == 200
  assert "/.kelso/handoff.js" in page.text
  assert 'id="handoff"' not in page.text
  data = visitor.get(
    f"https://{HOST}/.kelso/handoff.json", headers={"cookie": f"{HOST_COOKIE}={token}"}
  ).json()
  assert data == {"storage": {"k": "v"}, "landing": f"https://{HOST}/recipes?x=1"}

  again = visitor.get(
    f"https://{HOST}/.kelso/handoff.json", headers={"cookie": f"{HOST_COOKIE}={token}"}
  )
  assert again.status_code == 403
  assert visitor.get(f"https://{HOST}/.kelso/handoff.js").status_code == 200

  allowed = forward_auth(visitor, HOST, f"{HOST_COOKIE}={token}")
  assert allowed.status_code == 200 and "x-forwarded-user" not in allowed.headers


def test_linking_again_reuses_the_app_session_id(gateway, visitor, kelsod):
  add_johnny(gateway)
  link(visitor)
  relink(visitor, forward_auth(visitor, HOST))

  first, second = starts(kelsod)
  assert first["app_session_id"] == second["app_session_id"]
  assert len(gateway.store.q("SELECT * FROM app_sessions")) == 1


def test_the_next_visitor_session_never_gets_an_ended_ones_app_session(
  gateway, visitor, kelsod
):
  add_johnny(gateway)
  link(visitor)
  [sid] = [row["id"] for row in gateway.store.q("SELECT id FROM visitor_sessions")]
  kelsod["end_fails"] = True
  # SQLite gives the new visitor session the ended one's id.
  link(visitor)
  asyncio.run(gateway.sessions.sweep())

  assert [row["id"] for row in gateway.store.q("SELECT id FROM visitor_sessions")] == [
    sid
  ]
  first, second = starts(kelsod)
  assert first["app_session_id"] != second["app_session_id"]
  assert [e["app_session_id"] for e in ends(kelsod)] == [first["app_session_id"]]


def test_reused_session_id_cannot_redeem_prior_callback_code_or_handoff(
  gateway, visitor, kelsod
):
  aid = add_johnny(gateway)
  jane = add_account(gateway.store, "jane", "Jane", PASSWORD)
  grant_account(gateway.policy, STORAGE, HOST, jane, "bob")
  # Jane starts sign-in, gets a callback code, then signs out.
  start = forward_auth(visitor, HOST)
  cb_redirect = visitor.post(
    f"{AUTH}/domain-sign-in",
    data=asked(start) | {"username": "jane", "password": PASSWORD},
    headers=HEADERS,
  )
  assert cb_redirect.status_code == 303
  stale_callback = cb_redirect.headers["location"]
  [sid] = [row["id"] for row in gateway.store.q("SELECT id FROM visitor_sessions")]
  gateway.store.end_visitor_session(sid)

  # Johnny signs in and SQLite reuses the ended session id.
  _, new_sid = gateway.store.new_visitor_session("10.0.0.5", "Other", aid)
  assert new_sid == sid

  # Redeeming the first user's callback code must not attach to the new user's session.
  redeem = visitor.get(stale_callback, headers={"cookie": state_cookie(start)})
  assert redeem.status_code == 302
  assert redeem.headers["location"].startswith(f"{AUTH}/sign-in?")
  assert HOST_COOKIE not in redeem.cookies

  # An unclaimed local_storage handoff is bound to its host link, not the numeric sid.
  kelsod["start"] = {"local_storage": {"token": "admin-tok"}, "session": True}
  first_link = link(visitor)
  assert first_link.headers["location"] == f"https://{HOST}/.kelso/handoff"
  kelsod["start"] = {"session": True}
  second_link = link(visitor)
  assert second_link.headers["location"] == f"https://{HOST}/recipes?x=1"
  steal = visitor.get(
    f"https://{HOST}/.kelso/handoff.json",
    headers={"cookie": f"{HOST_COOKIE}={second_link.cookies[HOST_COOKIE]}"},
  )
  assert steal.status_code == 403 and "admin-tok" not in steal.text


def test_a_grant_changed_while_the_app_answers_is_not_linked(gateway, visitor, kelsod):
  aid = add_johnny(gateway)
  asked = gateway.kelsod._ask

  def regrant(request, address=""):
    grant_account(gateway.policy, STORAGE, HOST, aid, "bob")
    return asked(request, address)

  gateway.kelsod._ask = regrant
  callback = link(visitor)

  assert callback.headers["location"].startswith(f"{AUTH}/sign-in?")
  assert HOST_COOKIE not in callback.cookies
  assert gateway.store.q("SELECT * FROM host_links") == []


def test_a_session_ended_while_the_app_answers_is_not_linked_by_the_next_with_its_id(
  gateway, visitor, kelsod
):
  aid = add_johnny(gateway)
  asked = gateway.kelsod._ask

  def replace_session(request, address=""):
    if request["do"] == "start":
      [sid] = [r["id"] for r in gateway.store.q("SELECT id FROM visitor_sessions")]
      gateway.store.end_visitor_session(sid)
      _, reused = gateway.store.new_visitor_session("10.0.0.5", "Other", aid)
      assert reused == sid
    return asked(request, address)

  gateway.kelsod._ask = replace_session
  callback = link(visitor)

  assert callback.headers["location"].startswith(f"{AUTH}/sign-in?")
  assert HOST_COOKIE not in callback.cookies
  assert gateway.store.q("SELECT * FROM host_links") == []


def test_open_session_app_keeps_its_own_login_until_launched(gateway, visitor, kelsod):
  add_johnny(gateway)
  set_network(gateway.policy, STORAGE, HOST, scope="lan", grant="pass")
  signed = sign_in(visitor)
  cookie = f"{HOME_HINT}={signed.cookies[HOME_HINT]}; app=family"
  direct = forward_auth(visitor, HOST, cookie)
  assert direct.status_code == 200 and direct.headers["cookie"] == "app=family"
  assert not starts(kelsod)
  assert f"https://{HOST}/.kelso/open" in visitor.get(f"{AUTH}/").text


def test_open_links_the_browser_again(gateway, visitor, kelsod):
  add_johnny(gateway)
  cookie = f"{HOST_COOKIE}={link(visitor).cookies[HOST_COOKIE]}"

  again = visitor.get(f"https://{HOST}/.kelso/open", headers={"cookie": cookie})
  # GET /.kelso/open does not unlink before the new link succeeds.
  assert forward_auth(visitor, HOST, cookie).status_code == 200
  linked = relink(visitor, again)

  assert linked.headers["location"] == f"https://{HOST}/.kelso/handoff"
  assert forward_auth(visitor, HOST, cookie).status_code == 302
  assert len(starts(kelsod)) == 2


def test_pass_through_links_to_root_not_open(gateway, visitor, kelsod):
  aid = add_johnny(gateway)
  grant_account(gateway.policy, STORAGE, HOST, aid, None)
  link(visitor)
  assert f'href="https://{HOST}/"' in visitor.get(f"{AUTH}/").text


def test_passing_through_leaves_an_old_app_session_to_the_sweep(
  gateway, visitor, kelsod
):
  aid = add_johnny(gateway)
  link(visitor)
  grant_account(gateway.policy, STORAGE, HOST, aid, None)
  kelsod["end_fails"] = True

  linked = relink(visitor, forward_auth(visitor, HOST))

  assert linked.headers["location"] == f"https://{HOST}/recipes?x=1"
  asyncio.run(gateway.sessions.sweep())
  assert len(starts(kelsod)) == 1 and len(ends(kelsod)) == 1


@pytest.mark.parametrize(
  "result",
  [
    {"cookies": {"bad name": "v"}},
    {"cookies": {"__Host-kelso_gw_host": "v"}},
    {"cookies": {HOME_HINT: "1"}},
    {"cookies": {"app": "caf\u00e9"}},
    {"cookies": {"app": "a\r\nSet-Cookie: x=y"}},
    {"cookies": {"app": 1}},
    {"local_storage": ["k"]},
    {"entry_path": "//evil.example.com"},
    {"entry_path": "/ok\r\nX-Injected: 1"},
    {"entry_path": 0},
    {"expires_in": "soon"},
  ],
)
def test_a_result_the_browser_cannot_be_given_is_not_linked(
  gateway, visitor, kelsod, result
):
  add_johnny(gateway)
  kelsod["start"] = result | {"session": True}

  callback = link(visitor)

  assert callback.status_code == 502
  assert gateway.store.q("SELECT * FROM host_links") == []


def test_a_cookie_value_is_sent_as_it_is_and_expires_in_is_bounded(
  gateway, visitor, kelsod
):
  add_johnny(gateway)
  kelsod["start"] = {"cookies": {"app": "ab/c+d=="}, "session": True}
  kelsod["start"]["expires_in"] = 10**400

  callback = link(visitor)

  assert any(
    c.startswith("app=ab/c+d==;") for c in callback.headers.get_list("set-cookie")
  )
  [row] = gateway.store.q("SELECT expires FROM host_links")
  assert row["expires"] < time.time() + 401 * 86400


def test_an_app_whose_token_was_deleted_is_not_asked_of_this_host(gateway, kelsod):
  with pytest.raises(RuntimeError, match="was deleted"):
    asyncio.run(gateway.kelsod.end_sign_in("net.klso.far@gone", "main", "abc"))
  assert kelsod["asked"] == []


def test_cookies_are_set_for_the_host_and_kept(gateway, visitor, kelsod):
  add_johnny(gateway)
  kelsod["start"] = {"cookies": {"app": "new"}, "session": True}

  callback = link(visitor)

  assert callback.headers["location"] == f"https://{HOST}/recipes?x=1"
  [cookie] = [
    c for c in callback.headers.get_list("set-cookie") if c.startswith("app=")
  ]
  assert "app=new" in cookie and "Secure" in cookie and "Path=/" in cookie
  assert "HttpOnly" not in cookie and "Domain" not in cookie


@pytest.mark.parametrize(
  "result",
  [
    {"headers": {"X-User": "alice"}, "session": True},
    {"headers": {"X-User": "alice"}},
    {"cookies": {"__Host-kelso_gw_host": "x"}},
  ],
)
def test_a_result_the_gateway_cannot_apply_does_not_link(
  gateway, visitor, kelsod, result
):
  add_johnny(gateway)
  kelsod["start"] = result

  callback = link(visitor)

  assert callback.status_code == 502
  assert HOST_COOKIE not in callback.cookies


def test_a_refused_result_is_a_403(gateway, visitor, admin, kelsod):
  add_johnny(gateway)
  kelsod["start"] = {"refused": "no such user"}

  callback = link(visitor)

  assert callback.status_code == 403 and "Could not sign you in." in callback.text
  assert "no such user" not in callback.text
  page = " ".join(admin.get("/admin/status/now").text.split())
  assert "rejected signing in johnny as user <code>alice</code>" in page
  assert "no such user" not in page
  # On the app's hostname only /.kelso/ reaches the gateway.
  assets = re.findall(r'<link[^>]* href="(.*?)"', callback.text)
  assert len(assets) == 5 and "<script" not in callback.text
  for url in assets:
    assert url.startswith("/.kelso/")
    assert visitor.get(callback.request.url.join(url)).status_code == 200
  assert re.search(r'<svg [^>]*width="26" height="26"', callback.text)
  assert 'href="https://home.example.com/"' in callback.text
  assert HOST_COOKIE not in callback.cookies

  assert gateway.store.q("SELECT * FROM app_sessions") == []


def test_a_shared_result_leaves_no_spurious_app_session(gateway, visitor, kelsod):
  add_johnny(gateway)
  kelsod["start"] = {"cookies": {"shared": "ok"}}

  callback = link(visitor)

  assert callback.status_code == 302
  assert gateway.store.q("SELECT * FROM app_sessions") == []


def test_refused_after_expiry_unlinks_and_ends_old_session(gateway, visitor, kelsod):
  add_johnny(gateway)
  kelsod["start"] = {"local_storage": {"k": "v"}, "session": True, "expires_in": 60}
  cookie = f"{HOST_COOKIE}={link(visitor).cookies[HOST_COOKIE]}"
  gateway.store.q("UPDATE host_links SET expires = 1")

  kelsod["start"] = {"refused": "user deleted"}
  again = forward_auth(visitor, HOST, cookie)
  refused = relink(visitor, again)

  assert refused.status_code == 403
  assert forward_auth(visitor, HOST, cookie, accept="*/*").status_code == 401
  asyncio.run(gateway.sessions.sweep())
  assert len(ends(kelsod)) == 1
  assert gateway.store.q("SELECT * FROM app_sessions") == []


def test_changing_own_password_wakes_sweep(gateway, visitor, kelsod):
  add_johnny(gateway)
  other = new_visitor(gateway)
  link(other)
  link(visitor)
  woken = wakes(gateway)

  res = visitor.post(
    f"{AUTH}/own/password",
    data={"current": PASSWORD, "password": "new password 123"},
    headers=HEADERS,
  )

  assert res.status_code == 303
  assert woken
  asyncio.run(gateway.sessions.sweep())
  assert len(ends(kelsod)) == 1


def test_expired_visitor_session_on_read_wakes_sweep(gateway, visitor, kelsod):
  add_johnny(gateway)
  cookie = f"{HOST_COOKIE}={link(visitor).cookies[HOST_COOKIE]}"
  gateway.store.q("UPDATE visitor_sessions SET last_seen = 1")
  woken = wakes(gateway)

  assert forward_auth(visitor, HOST, cookie).status_code == 302
  assert woken
  asyncio.run(gateway.sessions.sweep())
  assert len(ends(kelsod)) == 1


def test_sweep_skips_failing_app_and_still_ends_others(gateway, visitor, kelsod):
  aid = add_johnny(gateway)
  other_app = "net.klso.other"
  sign_in = {"kind": "session", "header_names": []}
  gateway.store.put_route(
    "other.example.com",
    other_app,
    "example.com",
    "127.0.0.1",
    41007,
    "http",
    sign_in,
    "kelso",
  )
  grant_account(gateway.policy, other_app, "other.example.com", aid, "alice")
  gateway.store.q(
    "INSERT INTO app_sessions (id, visitor_session_id, app, host) VALUES (?, NULL, ?, ?)",
    "fail-1",
    STORAGE,
    HOST,
  )
  gateway.store.q(
    "INSERT INTO app_sessions (id, visitor_session_id, app, host) VALUES (?, NULL, ?, ?)",
    "fail-2",
    STORAGE,
    HOST,
  )
  gateway.store.q(
    "INSERT INTO app_sessions (id, visitor_session_id, app, host) VALUES (?, NULL, ?, ?)",
    "ok-1",
    other_app,
    "other.example.com",
  )

  def selective_end(method, path, payload=None, timeout=5):
    kelsod["asked"].append(payload)
    if payload["do"] == "end" and payload["app"] == STORAGE:
      raise RuntimeError("down")
    return {}

  gateway.kelsod._transport = selective_end
  asyncio.run(gateway.sessions.sweep())

  ended = ends(kelsod)
  assert [e["app_session_id"] for e in ended if e["app"] == other_app] == ["ok-1"]
  # A pass stops at an app's first failure.
  assert len([e for e in ended if e["app"] == STORAGE]) == 1
  assert [
    r["id"] for r in gateway.store.q("SELECT id FROM app_sessions ORDER BY id")
  ] == ["fail-1", "fail-2"]


def test_signing_out_ends_the_app_session(gateway, visitor, kelsod):
  add_johnny(gateway)
  link(visitor)
  [started] = starts(kelsod)
  asyncio.run(gateway.sessions.sweep())
  assert ends(kelsod) == []

  assert post(visitor, "/sign-out").status_code == 303
  asyncio.run(gateway.sessions.sweep())

  assert ends(kelsod) == [
    {
      "do": "end",
      "app": STORAGE,
      "route": "main",
      "app_session_id": started["app_session_id"],
    }
  ]
  assert gateway.store.q("SELECT * FROM app_sessions") == []


def test_deleting_a_grant_ends_the_app_session_and_a_failed_end_is_kept(
  gateway, visitor, kelsod
):
  aid = add_johnny(gateway)
  link(visitor)
  revoke_account(gateway.policy, STORAGE, HOST, aid)

  kelsod["end_fails"] = True
  asyncio.run(gateway.sessions.sweep())
  assert len(ends(kelsod)) == 1
  assert len(gateway.store.q("SELECT * FROM app_sessions")) == 1

  kelsod["end_fails"] = False
  asyncio.run(gateway.sessions.sweep())
  assert len(ends(kelsod)) == 2
  assert gateway.store.q("SELECT * FROM app_sessions") == []


def test_an_unrouted_apps_session_is_ended_or_goes_with_the_app(
  gateway, visitor, kelsod
):
  add_johnny(gateway)
  link(visitor)
  gateway.store.delete_route("storage.example.com")
  kelsod["end_fails"] = True

  asyncio.run(gateway.sessions.sweep())
  assert len(ends(kelsod)) == 1
  assert len(gateway.store.q("SELECT * FROM app_sessions")) == 1

  gateway.store.forget_app(STORAGE)
  assert gateway.store.q("SELECT * FROM app_sessions") == []


def test_a_session_level_app_gets_no_identity_headers_but_cookie(
  gateway, fake_frontend
):
  add_johnny(gateway)
  asyncio.run(gateway.push())
  [host] = fake_frontend.config["hosts"]
  assert (host["blocked"], host["take"]) == (False, [])


def test_a_result_past_its_time_is_started_again_when_a_page_opens(
  gateway, visitor, kelsod
):
  add_johnny(gateway)
  kelsod["start"] = {"local_storage": {"k": "v"}, "session": True, "expires_in": 60}
  cookie = f"{HOST_COOKIE}={link(visitor).cookies[HOST_COOKIE]}"
  assert forward_auth(visitor, HOST, cookie).status_code == 200

  gateway.store.q("UPDATE host_links SET expires = 1")
  # Only a page load restarts an expired app session.
  assert forward_auth(visitor, HOST, cookie, accept="*/*").status_code == 200
  post_req = visitor.get(
    "http://main:8000/forward-auth",
    headers={
      "x-forwarded-host": HOST,
      "x-forwarded-uri": "/save",
      "x-forwarded-method": "POST",
      "accept": "text/html",
      "cookie": cookie,
    },
  )
  assert post_req.status_code == 200
  again = forward_auth(visitor, HOST, cookie)
  assert again.status_code == 302
  sent = visitor.get(again.headers["location"])
  linked = visitor.get(
    sent.headers["location"], headers={"cookie": state_cookie(again)}
  )
  assert linked.headers["location"] == f"https://{HOST}/.kelso/handoff"
  first, second = starts(kelsod)
  assert first["app_session_id"] == second["app_session_id"]


def test_an_end_that_keeps_failing_is_said_once(gateway, visitor, kelsod, caplog):
  add_johnny(gateway)
  link(visitor)
  gateway.store.q("DELETE FROM host_links")
  kelsod["end_fails"] = True
  with caplog.at_level("WARNING"):
    asyncio.run(gateway.sessions.sweep())
    asyncio.run(gateway.sessions.sweep())
  assert len([r for r in caplog.records if "app session" in r.message]) == 1


def test_an_app_session_follows_its_routes_new_name(gateway):
  store = gateway.store
  aid = add_account(store, "jo", "Jo", PASSWORD)
  _, sid = store.new_visitor_session("10.0.0.9", "agent", aid)

  first = store.make_app_session(sid, "net.klso.a", "a.example.com", "main")
  again = store.make_app_session(sid, "net.klso.a", "a.example.com", "web")

  assert first == again
  assert [row["route"] for row in store.q("SELECT route FROM app_sessions")] == ["web"]


def test_an_end_that_never_works_does_not_hold_up_the_others(gateway, kelsod):
  for asid in ("a-bad", "b", "c"):
    gateway.store.q(
      "INSERT INTO app_sessions (id, visitor_session_id, app, host) VALUES (?, NULL, ?, ?)",
      asid,
      STORAGE,
      HOST,
    )
  down = {"a-bad", "b", "c"}

  def answer(method, path, payload=None, timeout=5):
    if payload["app_session_id"] in down:
      raise RuntimeError("exit 1")
    return {}

  gateway.kelsod._transport = answer
  for _ in range(4):
    asyncio.run(gateway.sessions.sweep())
  down -= {"b", "c"}
  for _ in range(2):
    asyncio.run(gateway.sessions.sweep())

  assert [r["id"] for r in gateway.store.q("SELECT id FROM app_sessions")] == ["a-bad"]


def test_another_account_gets_an_app_session_of_its_own(gateway, visitor, kelsod):
  aid = add_johnny(gateway)
  link(visitor)
  grant_account(gateway.policy, STORAGE, HOST, aid, "bob")
  relink(visitor, forward_auth(visitor, HOST))
  asyncio.run(gateway.sessions.sweep())

  first, second = starts(kelsod)
  assert (first["app_account"], second["app_account"]) == ("alice", "bob")
  assert first["app_session_id"] != second["app_session_id"]
  assert [e["app_session_id"] for e in ends(kelsod)] == [first["app_session_id"]]


def test_a_grant_put_again_while_the_app_answers_is_not_linked(
  gateway, visitor, kelsod
):
  aid = add_johnny(gateway)
  answer = gateway.kelsod._transport

  def grant_again(method, path, payload=None, timeout=5):
    if payload["do"] == "start":
      grant_account(gateway.policy, STORAGE, HOST, aid, "alice")
    return answer(method, path, payload, timeout)

  gateway.kelsod._transport = grant_again
  callback = link(visitor)

  assert "/sign-in?" in callback.headers["location"]
  assert HOST_COOKIE not in callback.cookies


@pytest.mark.parametrize("grant", ["api", "pass"])
def test_logout_blocks_app_credentials_before_cleanup(gateway, visitor, kelsod, grant):
  add_johnny(gateway)
  gateway.store.put_route(
    HOST,
    STORAGE,
    "example.com",
    "127.0.0.1",
    41006,
    "http",
    {
      "kind": "session",
      "check": {"path": "/me", "headers": ["Authorization"], "query": ["api_key"]},
    },
    "kelso",
  )
  token = "unique-session-credential"
  kelsod["start"]["session_token"] = token
  kelsod["start"]["cookies"] = {"app": "bound"}
  callback = link(visitor)
  cookie = f"{HOST_COOKIE}={callback.cookies[HOST_COOKIE]}"
  set_network(gateway.policy, STORAGE, HOST, scope="lan", grant=grant)
  gateway.checks._probe = lambda *args: 200

  def request(value, browser="", query=False):
    headers = {"x-forwarded-host": HOST, "cookie": browser, "x-forwarded-uri": "/me"}
    if query:
      headers["x-forwarded-uri"] += "?api_key=" + value
    else:
      headers["Authorization"] = f'MediaBrowser Client="Browser", Token="{value}"'
    return visitor.get("http://main:8000/forward-auth", headers=headers).status_code

  assert request(token, cookie) == 200
  # Paused, the browser keeps what it holds for when the app is back.
  gateway.store.set_paused(STORAGE, HOST, True)
  sent = {"x-forwarded-host": HOST, "cookie": cookie, "authorization": token}
  paused = visitor.get("http://main:8000/forward-auth", headers=sent)
  assert paused.status_code == 403 and "clear-site-data" not in paused.headers
  gateway.store.set_paused(STORAGE, HOST, False)
  assert request(token, cookie) == 200
  assert request(token) == 401
  assert request("independent-client") == 200
  assert visitor.get(callback.headers["location"]).status_code == 200
  revision = gateway.store.revisions[HOST]
  kelsod["end_fails"] = True
  assert post(visitor, "/sign-out").status_code == 303
  assert gateway.store.revisions[HOST] != revision
  assert visitor.get(f"https://{HOST}/.kelso/handoff.json").status_code == 403
  asyncio.run(gateway.sessions.sweep())
  assert gateway.store.unlinked_app_sessions()
  assert request(token, cookie) == 401
  assert request(token, query=True) == 401
  assert request("independent-client", "app=bound; app=other") == 401
  assert request("independent-client", "unrelated=bound") == 200
  assert request("independent-client") == 200
  kelsod["end_fails"] = False
  asyncio.run(gateway.sessions.sweep())
  assert not gateway.store.credential_owners()


def test_switch_networks_does_not_carry_the_other_app_identity(
  gateway, visitor, kelsod
):
  aid = add_johnny(gateway)
  grant_account(gateway.policy, STORAGE, HOST, aid, "bob", scope="lan")
  kelsod["start"]["session_token"] = "bob-token"
  old = link(visitor)
  assert starts(kelsod)[0]["app_account"] == "bob"
  cookie = f"{HOST_COOKIE}={old.cookies[HOST_COOKIE]}"
  headers = {
    "cookie": cookie,
    "x-forwarded-host": HOST,
    "authorization": "Bearer bob-token",
  }
  assert (
    visitor.get("http://main:8000/forward-auth", headers=headers).status_code == 200
  )
  visitor.headers.update(INTERNET)
  assert (
    visitor.get(
      f"https://{HOST}/.kelso/handoff.json", headers={"cookie": cookie}
    ).status_code
    == 403
  )
  assert (
    visitor.get("http://main:8000/forward-auth", headers=headers).status_code == 401
  )
  kelsod["start"]["session_token"] = "alice-token"
  new = relink(visitor, forward_auth(visitor, HOST, cookie))
  first, second = starts(kelsod)
  assert second["app_account"] == "alice"
  assert first["app_session_id"] != second["app_session_id"]
  headers["cookie"] = f"{HOST_COOKIE}={new.cookies[HOST_COOKIE]}"
  assert (
    visitor.get("http://main:8000/forward-auth", headers=headers).status_code == 401
  )
