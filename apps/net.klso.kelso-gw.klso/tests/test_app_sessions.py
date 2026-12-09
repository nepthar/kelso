import asyncio
import json
import time

import pytest
import yaml
from starlette.testclient import TestClient
from test_domain_accounts import HEADERS, PASSWORD, post
from test_visitor import AUTH, asked, forward_auth, state_cookie

STORAGE = "net.klso.demo-login-storage"
HOST = "storage.example.com"
HOST_COOKIE = "__Host-kelso_gw_host"


@pytest.fixture
def kelsod(gateway):
  """Every request the gateway sends kelsod, and what it answers each `start`."""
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
  sign_in = {"level": "session", "header_names": [], "accounts": ["alice", "bob"]}
  gw.store.put_route(
    "storage", STORAGE, "example.com", "127.0.0.1", 41006, "http", sign_in, "kelso"
  )
  gw.store.set_access(STORAGE, "passcode")
  aid = asyncio.run(gw.store.add_domain_account("johnny", "Johnny", PASSWORD))
  gw.store.put_grant(aid, STORAGE, "alice")
  gw.write_traefik()
  return aid


def link(client, cookie="app=old"):
  """Signs johnny in from a fresh redirect; the callback's response."""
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
  """A list that grows each time the store tells the sweep that sign-ins ended."""
  woken = []
  gw.store.set_on_sign_ins_ended(lambda: woken.append(True))
  return woken


def starts(kelsod):
  return [r for r in kelsod["asked"] if r["do"] == "start"]


def ends(kelsod):
  return [r for r in kelsod["asked"] if r["do"] == "end"]


def relink(client, start):
  """Follows a redirect to sign-in for a browser already signed in to the domain."""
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
  assert request["account"] == "alice" and request["origin"] == f"https://{HOST}"
  assert request["accepts"] == ["cookies", "local_storage"]

  token = callback.cookies[HOST_COOKIE]
  stranger = TestClient(gateway.visitor, follow_redirects=False).get(
    f"https://{HOST}/.kelso/handoff"
  )
  assert stranger.status_code == 302 and stranger.headers["location"] == "/"

  page = visitor.get(
    f"https://{HOST}/.kelso/handoff", headers={"cookie": f"{HOST_COOKIE}={token}"}
  )
  assert page.status_code == 200
  assert "/.kelso/handoff.js" in page.text
  data = json.loads(page.text.split('id="handoff">')[1].split("</script>")[0])
  assert data == {"storage": {"k": "v"}, "landing": f"https://{HOST}/recipes?x=1"}

  again = visitor.get(
    f"https://{HOST}/.kelso/handoff", headers={"cookie": f"{HOST_COOKIE}={token}"}
  )
  assert again.status_code == 302
  assert visitor.get(f"https://{HOST}/.kelso/handoff.js").status_code == 200

  allowed = forward_auth(visitor, HOST, f"{HOST_COOKIE}={token}")
  assert allowed.status_code == 200 and "x-forwarded-user" not in allowed.headers


def test_linking_again_reuses_the_app_session_id(gateway, visitor, kelsod):
  add_johnny(gateway)
  link(visitor)
  relink(visitor, forward_auth(visitor, HOST))

  first, second = starts(kelsod)
  assert first["session_id"] == second["session_id"]
  assert len(gateway.store.q("SELECT * FROM app_sessions")) == 1


def test_the_next_visitor_session_never_gets_an_ended_ones_app_session(
  gateway, visitor, kelsod
):
  add_johnny(gateway)
  link(visitor)
  [sid] = [row["id"] for row in gateway.store.q("SELECT id FROM visitor_sessions")]
  kelsod["end_fails"] = True
  # Signing in again ends the session; SQLite gives the new one its id.
  link(visitor)
  asyncio.run(gateway.sessions.sweep())

  assert [row["id"] for row in gateway.store.q("SELECT id FROM visitor_sessions")] == [
    sid
  ]
  first, second = starts(kelsod)
  assert first["session_id"] != second["session_id"]
  assert [e["session_id"] for e in ends(kelsod)] == [first["session_id"]]


def test_a_grant_changed_while_the_app_answers_is_not_linked(gateway, visitor, kelsod):
  aid = add_johnny(gateway)
  asked = gateway.kelsod._ask

  def regrant(request, address=""):
    gateway.store.put_grant(aid, STORAGE, "bob")
    return asked(request, address)

  gateway.kelsod._ask = regrant
  callback = link(visitor)

  assert callback.headers["location"].startswith(f"{AUTH}/sign-in?")
  assert HOST_COOKIE not in callback.cookies
  assert gateway.store.q("SELECT * FROM host_links") == []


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
  gateway.store.put_grant(aid, STORAGE, None)
  link(visitor)
  assert f'href="https://{HOST}/"' in visitor.get(f"{AUTH}/").text

  other = TestClient(gateway.visitor, follow_redirects=False)
  asyncio.run(gateway.store.add_passcode(STORAGE, "door", "secret12", None))
  start = forward_auth(other, HOST)
  sent = other.post(
    f"{AUTH}/sign-in",
    data=asked(start) | {"passcode": "secret12"},
    headers=HEADERS,
  )
  assert sent.status_code == 303
  assert f'href="https://{HOST}/"' in other.get(f"{AUTH}/").text


def test_passing_through_leaves_an_old_app_session_to_the_sweep(
  gateway, visitor, kelsod
):
  aid = add_johnny(gateway)
  link(visitor)
  gateway.store.put_grant(aid, STORAGE, None)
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
    asyncio.run(gateway.kelsod.end_sign_in("net.klso.far@gone", "abc"))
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


def test_a_refused_result_is_a_403(gateway, visitor, kelsod):
  add_johnny(gateway)
  kelsod["start"] = {"refused": "no such user"}

  callback = link(visitor)

  assert callback.status_code == 403 and "no such user" in callback.text
  assert HOST_COOKIE not in callback.cookies
  # A fresh refusal leaves no app_session row for the sweep to end.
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
  other = TestClient(gateway.visitor, follow_redirects=False)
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
  sign_in = {"level": "session", "header_names": [], "accounts": ["alice"]}
  gateway.store.put_route(
    "other", other_app, "example.com", "127.0.0.1", 41007, "http", sign_in, "kelso"
  )
  gateway.store.set_access(other_app, "passcode")
  gateway.store.put_grant(aid, other_app, "alice")
  gateway.store.q(
    "INSERT INTO app_sessions (id, session_id, app, host) VALUES (?, NULL, ?, ?)",
    "fail-1",
    STORAGE,
    HOST,
  )
  gateway.store.q(
    "INSERT INTO app_sessions (id, session_id, app, host) VALUES (?, NULL, ?, ?)",
    "fail-2",
    STORAGE,
    HOST,
  )
  gateway.store.q(
    "INSERT INTO app_sessions (id, session_id, app, host) VALUES (?, NULL, ?, ?)",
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
  assert [e["session_id"] for e in ended if e["app"] == other_app] == ["ok-1"]
  # Stopped after the first failure on STORAGE instead of retrying fail-2 in the same pass.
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
    {"do": "end", "app": STORAGE, "session_id": started["session_id"]}
  ]
  assert gateway.store.q("SELECT * FROM app_sessions") == []


def test_deleting_a_grant_ends_the_app_session_and_a_failed_end_is_kept(
  gateway, visitor, kelsod
):
  aid = add_johnny(gateway)
  link(visitor)
  gateway.store.delete_grant(aid, STORAGE)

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
  gateway.store.delete_route("storage")
  kelsod["end_fails"] = True

  asyncio.run(gateway.sessions.sweep())
  assert len(ends(kelsod)) == 1
  assert len(gateway.store.q("SELECT * FROM app_sessions")) == 1

  gateway.store.forget_app(STORAGE)
  assert gateway.store.q("SELECT * FROM app_sessions") == []


def test_a_session_level_app_gets_no_auth_response_headers_but_cookie(gateway):
  add_johnny(gateway)
  http = yaml.safe_load((gateway.config.traefik_dir / "dynamic.yml").read_text())[
    "http"
  ]

  auth = http["middlewares"]["net-klso-demo-login-storage-auth"]["forwardAuth"]
  assert auth["authResponseHeaders"] == ["Cookie"]


def test_a_result_past_its_time_is_started_again_when_a_page_opens(
  gateway, visitor, kelsod
):
  add_johnny(gateway)
  kelsod["start"] = {"local_storage": {"k": "v"}, "session": True, "expires_in": 60}
  cookie = f"{HOST_COOKIE}={link(visitor).cookies[HOST_COOKIE]}"
  assert forward_auth(visitor, HOST, cookie).status_code == 200

  gateway.store.q("UPDATE host_links SET expires = 1")
  # What the page already loaded asks for (and form POSTs) goes on; the next GET page starts again.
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
  assert first["session_id"] == second["session_id"]


def test_an_end_that_keeps_failing_is_said_once(gateway, visitor, kelsod, caplog):
  add_johnny(gateway)
  link(visitor)
  gateway.store.q("DELETE FROM host_links")
  kelsod["end_fails"] = True
  with caplog.at_level("WARNING"):
    asyncio.run(gateway.sessions.sweep())
    asyncio.run(gateway.sessions.sweep())
  assert len([r for r in caplog.records if "app session" in r.message]) == 1
