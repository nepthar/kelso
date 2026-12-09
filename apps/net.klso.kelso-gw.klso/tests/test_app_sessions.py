import asyncio
import json

import db
import pytest
import server
import yaml
from starlette.testclient import TestClient
from test_domain_accounts import HEADERS, PASSWORD, post
from test_visitor import AUTH, asked, forward_auth, state_cookie

import apps

STORAGE = "net.klso.demo-login-storage"
HOST = "storage.example.com"
HOST_COOKIE = "__Host-kelso_gw_host"


@pytest.fixture
def kelsod(monkeypatch):
  """Every request the gateway sends kelsod, and what it answers each `start`."""
  fake = {"asked": [], "start": {"local_storage": {"k": "v"}, "session": True}}

  def answer(method, path, payload=None, timeout=5):
    fake["asked"].append(payload)
    if payload["do"] == "end":
      if fake.get("end_fails"):
        raise RuntimeError("the app is not running")
      return {}
    return fake["start"]

  monkeypatch.setattr(apps, "_kelsod", answer)
  return fake


def add_johnny():
  sign_in = {"level": "session", "header_names": [], "accounts": ["alice", "bob"]}
  db.put_route(
    "storage", STORAGE, "example.com", "127.0.0.1", 41006, "http", sign_in, "kelso"
  )
  db.set_access(STORAGE, "passcode")
  aid = asyncio.run(db.add_domain_account("johnny", "Johnny", PASSWORD))
  db.put_grant(aid, STORAGE, "alice")
  apps.write_traefik(db.all_access())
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


def starts(kelsod):
  return [r for r in kelsod["asked"] if r["do"] == "start"]


def test_a_session_level_app_hands_its_storage_to_the_linked_browser_once(
  gateway, visitor, kelsod
):
  add_johnny()
  callback = link(visitor)

  assert callback.status_code == 302
  assert callback.headers["location"] == f"https://{HOST}/.kelso/handoff"
  assert callback.headers["clear-site-data"] == '"storage"'
  [request] = starts(kelsod)
  assert request["account"] == "alice" and request["origin"] == f"https://{HOST}"
  assert request["accepts"] == ["headers", "cookies", "local_storage"]

  token = callback.cookies[HOST_COOKIE]
  stranger = TestClient(server.visitor, follow_redirects=False).get(
    f"https://{HOST}/.kelso/handoff"
  )
  assert stranger.status_code == 302 and stranger.headers["location"] == "/"

  page = visitor.get(
    f"https://{HOST}/.kelso/handoff", headers={"cookie": f"{HOST_COOKIE}={token}"}
  )
  assert page.status_code == 200
  assert "Signing you in to" in page.text and "/.kelso/handoff.js" in page.text
  data = page.text.split('type="application/json" id="handoff">')[1]
  data = json.loads(data.split("</script>")[0])
  assert data == {"storage": {"k": "v"}, "landing": f"https://{HOST}/recipes?x=1"}

  again = visitor.get(
    f"https://{HOST}/.kelso/handoff", headers={"cookie": f"{HOST_COOKIE}={token}"}
  )
  assert again.status_code == 302
  assert visitor.get(f"https://{HOST}/.kelso/handoff.js").status_code == 200

  allowed = forward_auth(visitor, HOST, f"{HOST_COOKIE}={token}")
  assert allowed.status_code == 200 and "x-forwarded-user" not in allowed.headers


def test_linking_again_reuses_the_app_session_id(gateway, visitor, kelsod):
  add_johnny()
  link(visitor)
  link(visitor)

  first, second = starts(kelsod)
  assert first["session_id"] == second["session_id"]
  assert len(db.q("SELECT * FROM app_sessions")) == 1


def test_cookies_are_set_for_the_host_and_kept(gateway, visitor, kelsod):
  add_johnny()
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
    {"cookies": {"__Host-kelso_gw_host": "x"}},
  ],
)
def test_a_result_the_gateway_cannot_apply_does_not_link(
  gateway, visitor, kelsod, result
):
  add_johnny()
  kelsod["start"] = result

  callback = link(visitor)

  assert callback.status_code == 502
  assert HOST_COOKIE not in callback.cookies


def test_a_refused_result_is_a_403(gateway, visitor, kelsod, monkeypatch):
  add_johnny()
  kelsod["start"] = {"refused": "no such user"}

  callback = link(visitor)

  assert callback.status_code == 403 and "no such user" in callback.text
  assert HOST_COOKIE not in callback.cookies


def ends(kelsod):
  return [r for r in kelsod["asked"] if r["do"] == "end"]


def test_signing_out_ends_the_app_session(gateway, visitor, kelsod):
  add_johnny()
  link(visitor)
  [started] = starts(kelsod)
  asyncio.run(server.sweep())
  assert ends(kelsod) == []

  assert post(visitor, "/sign-out").status_code == 303
  asyncio.run(server.sweep())

  assert ends(kelsod) == [
    {"do": "end", "app": STORAGE, "session_id": started["session_id"]}
  ]
  assert db.q("SELECT * FROM app_sessions") == []


def test_deleting_a_grant_ends_the_app_session_and_a_failed_end_is_kept(
  gateway, visitor, kelsod
):
  aid = add_johnny()
  link(visitor)
  db.delete_grant(aid, STORAGE)

  kelsod["end_fails"] = True
  asyncio.run(server.sweep())
  assert len(ends(kelsod)) == 1
  assert len(db.q("SELECT * FROM app_sessions")) == 1

  kelsod["end_fails"] = False
  asyncio.run(server.sweep())
  assert len(ends(kelsod)) == 2
  assert db.q("SELECT * FROM app_sessions") == []


def test_an_unrouted_apps_session_is_ended_or_goes_with_the_app(
  gateway, visitor, kelsod
):
  add_johnny()
  link(visitor)
  db.delete_route("storage")
  kelsod["end_fails"] = True

  asyncio.run(server.sweep())
  assert len(ends(kelsod)) == 1
  assert len(db.q("SELECT * FROM app_sessions")) == 1

  db.forget_app(STORAGE)
  assert db.q("SELECT * FROM app_sessions") == []


def test_a_session_level_app_gets_no_auth_response_headers_but_cookie(gateway):
  add_johnny()
  http = yaml.safe_load((gateway / "traefik" / "dynamic.yml").read_text())["http"]

  auth = http["middlewares"]["net-klso-demo-login-storage-auth"]["forwardAuth"]
  assert auth["authResponseHeaders"] == ["Cookie"]


def test_a_result_past_its_time_is_started_again_when_a_page_opens(
  gateway, visitor, kelsod
):
  add_johnny()
  kelsod["start"] = {"local_storage": {"k": "v"}, "session": True, "expires_in": 60}
  cookie = f"{HOST_COOKIE}={link(visitor).cookies[HOST_COOKIE]}"
  assert forward_auth(visitor, HOST, cookie).status_code == 200

  db.q("UPDATE host_links SET expires = 1")
  # What the page already loaded asks for goes on; the next page starts again.
  assert forward_auth(visitor, HOST, cookie, accept="*/*").status_code == 200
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
  add_johnny()
  link(visitor)
  db.q("DELETE FROM host_links")
  kelsod["end_fails"] = True
  with caplog.at_level("WARNING"):
    asyncio.run(server.sweep())
    asyncio.run(server.sweep())
  assert len([r for r in caplog.records if "app session" in r.message]) == 1
