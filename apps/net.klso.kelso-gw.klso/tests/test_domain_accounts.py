import asyncio
import re
import time

import db
import pyotp
import pytest
import web
from conftest import (
  add_account,
  add_mealie,
  add_wiki,
  grant_account,
  grant_body,
  grants_of,
  revoke_account,
  sent_from,
  set_network,
)
from fastapi.testclient import TestClient
from page_checks import check_page
from policy import Network
from test_visitor import AUTH, INTERNET, MEALIE_HOST, asked, forward_auth, state_cookie
from throttle import LOCKDOWN_AT
from visitor import app_card

MEALIE = "net.klso.mealie"
PASSWORD = "long enough"
HEADERS = {"origin": AUTH, "x-forwarded-for": "10.0.0.9"}


def add_johnny(gw, app_account="steve"):
  add_mealie(gw)
  uid = add_account(gw.store, "johnny", "Johnny", PASSWORD)
  if app_account is not False:
    grant_account(gw.policy, MEALIE, "mealie.example.com", uid, app_account)
  return uid


def sign_in(client, username="johnny", password=PASSWORD, **extra):
  data = {"username": username, "password": password} | extra
  return client.post(f"{AUTH}/domain-sign-in", data=data, headers=HEADERS)


def post(client, path, **data):
  return client.post(f"{AUTH}{path}", data=data, headers=HEADERS)


def test_a_domain_account_signs_in_and_sees_its_apps(gateway, visitor):
  uid = add_johnny(gateway)
  gateway.store.put_route(
    "bread.example.com",
    "sh.parker.bread",
    "example.com",
    "10.0.0.5",
    80,
    "http",
    None,
    "kelso",
  )
  grant_account(gateway.policy, "sh.parker.bread", "bread.example.com", uid, None)
  signed_out = visitor.get(f"{AUTH}/")
  assert 'name="username"' in signed_out.text
  assert "Welcome to example.com" in signed_out.text

  assert sign_in(visitor, password="wrong").status_code == 401
  assert sign_in(visitor, "Johnny@example.com").status_code == 303
  home = visitor.get(f"{AUTH}/")
  assert f'href="https://{MEALIE_HOST}/"' in home.text and "as steve" in home.text
  # By the name shown, not the app id.
  assert re.findall(r"<b>(.*?)</b>", home.text) == ["bread", "mealie"]

  assert post(visitor, "/sign-out").status_code == 303
  assert 'name="username"' in visitor.get(f"{AUTH}/").text


def test_open_header_app_discovers_home_identity(gateway, admin, visitor):
  add_mealie(
    gateway,
    auth=False,
    sign_in={
      "kind": "header",
      "header_names": ["X-Forwarded-User"],
      "open_paths": ["/public/"],
      "login_paths": ["/login"],
    },
  )
  body = grant_body(MEALIE_HOST, "all", level="user")
  created = admin.post("/api/grants", json=body)
  assert created.status_code == 201
  gid = created.json()["id"]
  add_account(gateway.store, "johnny", "Johnny", PASSWORD)
  guest = forward_auth(visitor, MEALIE_HOST)
  assert guest.status_code == 200 and "x-forwarded-user" not in guest.headers

  signed = sign_in(visitor)
  hint = f"{web.HOME_HINT}={signed.cookies[web.HOME_HINT]}"
  assert "Domain=example.com" in signed.headers["set-cookie"]
  # A browser signed in before the hint existed gets it on Home.
  v_cookie = (
    f"{gateway.web.visitor_cookie}={signed.cookies[gateway.web.visitor_cookie]}"
  )
  healed = visitor.get(f"{AUTH}/", headers={"cookie": v_cookie})
  assert f"{web.HOME_HINT}=1" in healed.headers["set-cookie"]

  fetch = forward_auth(visitor, MEALIE_HOST, hint, accept="application/json")
  assert fetch.status_code == 200 and fetch.headers["cookie"] == ""
  login_nav = forward_auth(visitor, MEALIE_HOST, hint, uri="/login")
  assert login_nav.status_code == 302
  assert "kelso-gw-count" not in login_nav.headers
  assert "kelso-gw-login" not in login_nav.headers

  start = forward_auth(visitor, MEALIE_HOST, hint)
  assert start.status_code == 302
  sent = visitor.get(start.headers["location"])
  linked = visitor.get(
    sent.headers["location"], headers={"cookie": f"{hint}; {state_cookie(start)}"}
  )
  assert linked.headers["location"] == f"https://{MEALIE_HOST}/recipes?x=1"
  assert not any(
    c.startswith(f"{web.HOME_HINT}=") for c in linked.headers.get_list("set-cookie")
  )
  cookie = f"{hint}; {web.HOST_COOKIE}={linked.cookies[web.HOST_COOKIE]}"
  allowed = forward_auth(visitor, MEALIE_HOST, cookie)
  assert allowed.headers["x-forwarded-user"] == "johnny"
  assert allowed.headers["cookie"] == ""

  # Updating or deleting an All domain accounts grant clears host links.
  assert (
    admin.put(f"/api/grants/{gid}", json=body | {"level": "pass"}).status_code == 200
  )
  assert gateway.store.q("SELECT * FROM host_links") == []
  assert admin.put(f"/api/grants/{gid}", json=body).status_code == 200
  start2 = forward_auth(visitor, MEALIE_HOST, hint)
  relinked = visitor.get(
    visitor.get(start2.headers["location"]).headers["location"],
    headers={"cookie": f"{hint}; {state_cookie(start2)}"},
  )
  assert gateway.store.q("SELECT * FROM host_links")
  assert admin.delete(f"/api/grants/{gid}").status_code == 200
  assert gateway.store.q("SELECT * FROM host_links") == []

  # An App-only header route never redirects open paths to Home.
  alice = add_account(gateway.store, "alice", "Alice", PASSWORD)
  grant_account(gateway.policy, MEALIE, MEALIE_HOST, alice, "alice")
  set_network(gateway.policy, MEALIE, MEALIE_HOST, scope="lan", grant="api")
  public = forward_auth(visitor, MEALIE_HOST, hint, uri="/public/info")
  assert public.status_code == 200 and "x-forwarded-user" not in public.headers

  # Restore open + All domain accounts to verify stale hint clearing on sign-out.
  set_network(gateway.policy, MEALIE, MEALIE_HOST, scope="lan", grant="pass")
  signed_out = post(visitor, "/sign-out")
  assert web.HOME_HINT in signed_out.headers["set-cookie"]
  home_stale = visitor.get(f"{AUTH}/", headers={"cookie": hint})
  assert "Max-Age=0" in home_stale.headers["set-cookie"]
  stale = forward_auth(
    visitor,
    MEALIE_HOST,
    f"{hint}; {web.HOST_COOKIE}={relinked.cookies[web.HOST_COOKIE]}",
  )
  back = visitor.get(stale.headers["location"])
  assert back.headers["location"] == f"https://{MEALIE_HOST}/recipes?x=1"
  assert "Max-Age=0" in back.headers["set-cookie"]


def test_a_grant_signs_the_visitor_in_to_the_app_as_its_account(gateway, visitor):
  gateway.kelsod._transport = lambda method, path, payload=None, timeout=5: {
    "headers": {"X-Forwarded-User": payload["app_account"]},
    "entry_path": "/login?redirect=${return_path}",
  }
  uid = add_johnny(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  location = start.headers["location"]
  assert 'name="username"' in visitor.get(location).text
  sent = sign_in(visitor, **asked(start))
  assert sent.status_code == 303
  linked = visitor.get(
    sent.headers["location"], headers={"cookie": state_cookie(start)}
  )
  assert (
    linked.headers["location"]
    == f"https://{MEALIE_HOST}/login?redirect=%2Frecipes%3Fx%3D1"
  )
  token = linked.cookies["__Host-kelso_gw_host"]
  cookie = f"__Host-kelso_gw_host={token}"
  allowed = forward_auth(visitor, MEALIE_HOST, cookie)
  assert allowed.status_code == 200
  assert allowed.headers["x-forwarded-user"] == "steve"

  again = visitor.get(location)
  assert again.status_code == 303 and "/.kelso/callback" in again.headers["location"]

  revoke_account(gateway.policy, MEALIE, "mealie.example.com", uid)
  # The last account's grant is gone, so there is no sign-in to send them to.
  assert forward_auth(visitor, MEALIE_HOST, cookie).status_code == 403
  assert visitor.get(location).status_code == 403


def test_without_a_grant_a_domain_sign_in_is_unauthorized(gateway, visitor):
  uid = add_johnny(gateway, app_account=False)
  other = add_account(gateway.store, "other", "", PASSWORD)
  grant_account(gateway.policy, MEALIE, MEALIE_HOST, other)
  ret = f"https://{MEALIE_HOST}/"
  refused = sign_in(visitor, app=MEALIE, **{"return": ret})
  assert refused.status_code == 403
  assert "has not been granted access" in refused.text
  assert 'action="/sign-out"' in refused.text

  # If access is withdrawn before the callback on the app's host, /sign-out
  # would go to the app, so only Your apps is shown.
  grant_account(gateway.policy, MEALIE, MEALIE_HOST, uid)
  start = forward_auth(visitor, MEALIE_HOST)
  visitor_cookie = (
    f"{gateway.web.visitor_cookie}={refused.cookies[gateway.web.visitor_cookie]}"
  )
  sent = visitor.get(start.headers["location"], headers={"cookie": visitor_cookie})
  revoke_account(gateway.policy, MEALIE, MEALIE_HOST, uid)
  callback = visitor.get(
    sent.headers["location"], headers={"cookie": state_cookie(start)}
  )
  assert callback.status_code == 403
  assert 'href="https://home.example.com/"' in callback.text
  assert 'action="/sign-out"' not in callback.text


def test_wrong_passwords_are_limited(gateway, visitor):
  add_johnny(gateway)
  for _ in range(3):
    assert sign_in(visitor, password="wrong").status_code == 401
  assert sign_in(visitor).status_code == 429


@pytest.mark.parametrize("via_app", [False, True])
def test_internet_sign_in_without_an_authenticator(gateway, visitor, via_app):
  add_johnny(gateway)
  start = forward_auth(visitor, MEALIE_HOST) if via_app else None
  url = start.headers["location"] if via_app else f"{AUTH}/"
  assert 'name="code"' not in visitor.get(url, headers=INTERNET).text
  data = asked(start) if via_app else {}
  visitor.headers.update(INTERNET)
  for name, password in (("unknown", PASSWORD), ("johnny", "wrong")):
    refused = sign_in(visitor, name, password, **data)
    assert refused.status_code == 401 and "Wrong username or password." in refused.text
    assert refused.headers["kelso-gw-count"] == "1"
  accepted = sign_in(visitor, "Johnny@example.com", **data)
  assert accepted.status_code == 303
  assert accepted.headers["location"].startswith(
    f"https://{MEALIE_HOST}/" if via_app else "/"
  )


@pytest.mark.parametrize("remote", [True, False])
def test_first_authenticator_from_either_network_and_local_replacement(
  gateway, visitor, caplog, remote
):
  uid = add_johnny(gateway)
  if remote:
    visitor.headers.update(INTERNET)
  assert sign_in(visitor).status_code == 303
  url = f"{AUTH}/settings?authenticator"
  for action in ("Set up", "Replace"):
    if action == "Replace":
      away = visitor.get(url, headers=INTERNET)
      assert away.status_code == 200 and 'action="/own/totp"' not in away.text
      visitor.headers.update(sent_from("10.0.0.9"))
    assert action + " authenticator" in visitor.get(f"{AUTH}/settings").text
    setup = check_page(visitor, url)
    secret = setup.context["setup"]["secret"]
    assert secret in setup.text and 'class="segno"' in setup.text
    data = dict(
      current=PASSWORD,
      token=setup.context["setup"]["token"],
      code=pyotp.TOTP(secret).now(),
    )
    assert post(visitor, "/own/totp", token="é").status_code == 400
    retry = post(visitor, "/own/totp", **(data | {"current": "wrong"}))
    assert retry.status_code == 401 and secret in retry.text
    assert post(visitor, "/own/totp", **(data | {"code": "x"})).status_code == 400
    assert bool(gateway.store.domain_account(uid)["enrolled"]) == (action == "Replace")
    caplog.clear()
    with caplog.at_level("INFO"):
      assert post(visitor, "/own/totp", **data).status_code == 303
    assert "authenticator set domain_account=johnny" in caplog.text
    assert secret not in caplog.text and data["token"] not in caplog.text
    for stale in (data, data | {"current": "wrong"}, {"token": "invalid"}):
      blocked = visitor.post(f"{AUTH}/own/totp", headers=HEADERS | INTERNET, data=stale)
      assert blocked.status_code == 403 and secret not in blocked.text
    account = check(gateway, "johnny", PASSWORD)
    assert account["id"] == uid and secret.encode() not in account["totp"]
    assert not gateway.store.accept_code(account, data["code"])
    assert secret not in visitor.get(f"{AUTH}/settings").text
  assert sign_in(visitor).status_code == 303


def test_remote_setup_stops_if_another_browser_enrolls_during_password_check(
  gateway, visitor
):
  uid = add_johnny(gateway)
  visitor.headers.update(INTERNET)
  assert sign_in(visitor).status_code == 303
  setup = visitor.get(f"{AUTH}/settings?authenticator").context["setup"]
  check_password = gateway.store.check_domain_account

  async def enroll(name, password):
    account = await check_password(name, password)
    gateway.store.set_totp(uid, pyotp.random_base32(), 0)
    return account

  gateway.store.check_domain_account = enroll
  blocked = post(
    visitor,
    "/own/totp",
    token=setup["token"],
    current=PASSWORD,
    code=pyotp.TOTP(setup["secret"]).now(),
  )
  assert blocked.status_code == 403 and setup["secret"] not in blocked.text


@pytest.mark.parametrize("via_app", [False, True])
def test_internet_sign_in_needs_password_and_one_unused_code(gateway, visitor, via_app):
  uid = add_johnny(gateway)
  otp = pyotp.TOTP(pyotp.random_base32())
  gateway.store.set_totp(uid, otp.secret, 0)
  visitor.headers.update(INTERNET)
  wrong = sign_in(visitor, password="wrong")
  assert wrong.status_code == 401 and 'name="code"' not in wrong.text
  code = otp.now()
  assert gateway.metrics.auth_log()[0]["name"] is None
  start = forward_auth(visitor, MEALIE_HOST) if via_app else None
  step = sign_in(visitor, code=code, **(asked(start) if via_app else {}))
  assert step.status_code == 200 and 'name="code"' in step.text
  assert PASSWORD not in step.text and 'name="password"' not in step.text
  assert not gateway.store.domain_account_sessions(uid)
  token = step.context["challenge"]

  def attempt(challenge, code):
    return post(
      visitor,
      "/domain-sign-in",
      challenge=challenge,
      code=code,
      app="tampered",
      state="tampered",
      **{"return": "https://example.invalid/"},
    )

  assert attempt(token, "").status_code == 401
  assert gateway.metrics.auth_log()[0]["name"] == "johnny"
  sent = attempt(token, code)
  assert sent.status_code == 303
  if via_app:
    linked = visitor.get(
      sent.headers["location"], headers={"cookie": state_cookie(start)}
    )
    assert linked.headers["location"].startswith(f"https://{MEALIE_HOST}/")
  else:
    assert sent.headers["location"] == "/"
  post(visitor, "/sign-out")
  assert attempt(token, code).status_code == 401
  second = sign_in(visitor).context["challenge"]
  assert attempt(second, code).status_code == 401
  assert attempt(second, code).status_code == 429
  assert gateway.metrics.auth_log()[0]["name"] == "johnny"
  visitor.headers.update(sent_from("10.0.0.9"))
  assert sign_in(visitor).status_code == 303


@pytest.mark.parametrize("change", ["reset", "replace", "expire", "evict"])
def test_unfinished_internet_sign_in_can_expire_or_be_invalidated(
  gateway, visitor, change, monkeypatch
):
  uid = add_johnny(gateway)
  otp = pyotp.TOTP(pyotp.random_base32())
  gateway.store.set_totp(uid, otp.secret, 0)
  visitor.headers.update(INTERNET)
  if change == "expire":
    monkeypatch.setattr("visitor.CHALLENGE_SECONDS", 0)
  if change == "evict":
    monkeypatch.setattr("visitor.MAX_CHALLENGES", 1)
  token = sign_in(visitor).context["challenge"]
  if change == "evict":
    assert sign_in(visitor).status_code == 200
  elif change == "reset":
    gateway.store.reset_password(uid)
  elif change == "replace":
    gateway.store.set_totp(uid, pyotp.random_base32(), 0)
  expired = post(visitor, "/domain-sign-in", challenge=token, code=otp.now())
  assert expired.status_code == 401 and "Sign-in expired." in expired.text
  assert 'name="code"' not in expired.text and "kelso-gw-count" not in expired.headers
  assert not gateway.metrics.auth_log()
  assert not gateway.store.domain_account_sessions(uid)


def test_wrong_passwords_limit_their_address_on_every_account(gateway, visitor):
  add_johnny(gateway)
  add_account(gateway.store, "maria", "Maria", PASSWORD)
  for name in ("nobody", "someone-else", "johnny"):
    assert sign_in(visitor, username=name, password="wrong").status_code == 401
  assert sign_in(visitor, username="maria").status_code == 429
  elsewhere = HEADERS | {"x-forwarded-for": "10.0.0.10"}
  data = {"username": "johnny", "password": PASSWORD}
  sent = visitor.post(f"{AUTH}/domain-sign-in", data=data, headers=elsewhere)
  assert sent.status_code == 303


def test_a_domain_account_changes_its_own_profile_and_password(gateway, visitor):
  uid = add_johnny(gateway)
  _, phone = gateway.store.new_visitor_session("10.0.0.7", "Firefox/1", uid)
  sign_in(visitor)
  home = visitor.get(f"{AUTH}/").text
  assert "Your apps" in home and "10.0.0.7" not in home
  settings = visitor.get(f"{AUTH}/settings").text
  assert "10.0.0.7" in settings and "Your apps</h2>" not in settings

  post(visitor, "/own/profile", name="John", email="j@example.com")
  assert gateway.store.domain_account(uid)["email"] == "j@example.com"
  assert post(visitor, "/own/profile", email="nope").status_code == 400
  long = post(visitor, "/own/profile", name="n" * 101)
  assert long.status_code == 400 and "at most 100 characters" in long.text

  wrong = post(visitor, "/own/password", current="x", password="a" * 9)
  assert wrong.status_code == 401
  assert asyncio.run(gateway.store.check_domain_account("johnny", PASSWORD))
  changed = post(visitor, "/own/password", current=PASSWORD, password="a" * 9)
  assert changed.status_code == 303
  assert asyncio.run(gateway.store.check_domain_account("johnny", "a" * 9))
  assert [s["id"] for s in gateway.store.domain_account_sessions(uid)] != [phone]
  assert len(gateway.store.domain_account_sessions(uid)) == 1
  assert "johnny" in visitor.get(f"{AUTH}/").text


def test_a_domain_account_ends_its_other_browser_but_not_someone_elses(
  gateway, visitor
):
  uid = add_johnny(gateway)
  maria = add_account(gateway.store, "maria", "", PASSWORD)
  _, phone = gateway.store.new_visitor_session("10.0.0.7", "Firefox/1", uid)
  _, hers = gateway.store.new_visitor_session("10.0.0.8", "Firefox/1", maria)
  sign_in(visitor)
  post(visitor, f"/own/sessions/{hers}/end")
  post(visitor, f"/own/sessions/{phone}/end")
  assert gateway.store.visitor_session_by_id(
    hers
  ) and not gateway.store.visitor_session_by_id(phone)


def test_forms_from_another_site_are_refused(gateway, visitor):
  uid = add_johnny(gateway)
  sign_in(visitor)
  [session] = gateway.store.domain_account_sessions(uid)
  elsewhere = {"origin": "https://evil.example"}
  forms = {
    "/domain-sign-in": {"username": "johnny", "password": PASSWORD},
    "/own/totp": {"current": PASSWORD},
    "/own/profile": {"name": "Mallory"},
    "/own/password": {"current": PASSWORD, "password": "a" * 9},
    "/set-password": {
      "token": gateway.store.new_password_link(uid),
      "password": "a" * 9,
    },
    f"/own/sessions/{session['id']}/end": {},
    "/sign-out": {},
  }
  for path, data in forms.items():
    for headers in (elsewhere, {}):
      refused = visitor.post(f"{AUTH}{path}", data=data, headers=headers)
      assert refused.status_code == 403, path
  assert gateway.store.domain_account(uid)["name"] == "Johnny"
  assert asyncio.run(gateway.store.check_domain_account("johnny", PASSWORD))
  assert len(gateway.store.domain_account_sessions(uid)) == 1


def test_disabling_the_only_account_closes_the_host_during_sign_in(gateway, visitor):
  uid = add_johnny(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = sign_in(visitor, **asked(start))
  gateway.store.set_active(uid, False)
  again = visitor.get(sent.headers["location"], headers={"cookie": state_cookie(start)})
  assert again.status_code == 403


def check(gw, username, password):
  return asyncio.run(gw.store.check_domain_account(username, password))


def password_link(admin, sent):
  assert sent.status_code == 303
  page = admin.get(sent.headers["location"])
  assert "password-link" not in admin.get(sent.headers["location"]).text
  assert page.headers["cache-control"] == "no-store"
  link = re.search(r'password-link">([^<]+)<', page.text).group(1)
  assert link.startswith(f"{AUTH}/set-password?token=")
  return link


def use_link(client, link, password):
  return post(
    client, "/set-password", token=link.partition("token=")[2], password=password
  )


def test_a_password_link_works_once_and_only_when_a_password_is_saved(
  gateway, admin, visitor, caplog
):
  gateway.throttle.limits = dict.fromkeys(gateway.throttle.limits, 100)
  uid = add_johnny(gateway)
  sign_in(visitor)
  reset = f"/admin/domain-accounts/{uid}/password"
  replaced = password_link(admin, admin.post(reset))
  with caplog.at_level("INFO"):
    link = password_link(admin, admin.post(reset))
  issued = "admin signed out and issued a set password link for domain_account=johnny"
  assert issued in caplog.text
  assert link.partition("token=")[2] not in caplog.text
  assert link.partition("token=")[2] not in str(
    [tuple(r) for r in gateway.store.q("SELECT * FROM password_links")]
  )

  for _ in range(2):
    assert "<b>johnny</b>" in check_page(visitor, link).text
  short = use_link(visitor, link, "short")
  assert short.status_code == 400 and "at least 8 characters" in short.text

  caplog.clear()
  with caplog.at_level("INFO"):
    saved = use_link(visitor, link, "my own choice")
  assert "password set through a link domain_account=johnny" in caplog.text
  assert saved.status_code == 303
  home = visitor.get(f"{AUTH}{saved.headers['location']}").text
  assert "Password saved. Sign in with it." in home and 'name="username"' in home
  assert sign_in(visitor, password="my own choice").status_code == 303
  post(visitor, "/sign-out")
  assert gateway.store.domain_account_sessions(uid) == []
  assert not check(gateway, "johnny", PASSWORD)
  assert check(gateway, "johnny", "my own choice")

  expired = password_link(admin, admin.post(reset))
  gateway.store.q("UPDATE password_links SET expires = ?", time.time() - 1)
  unknown = f"{AUTH}/set-password?token=nope"
  dead = [
    answer
    for bad in (link, replaced, expired, unknown)
    for answer in (visitor.get(bad), use_link(visitor, bad, "somebody else's"))
  ]
  assert {(r.status_code, r.text) for r in dead} == {(400, dead[0].text)}
  assert "Ask whoever runs this gateway" in dead[0].text


def test_a_reset_signs_out_and_ends_the_old_password_at_once(gateway, admin, visitor):
  gateway.throttle.limits = dict.fromkeys(gateway.throttle.limits, 100)
  uid = add_johnny(gateway)
  start = forward_auth(visitor, MEALIE_HOST)
  sent = sign_in(visitor, **asked(start))
  linked = visitor.get(
    sent.headers["location"], headers={"cookie": state_cookie(start)}
  )
  app_cookie = f"__Host-kelso_gw_host={linked.cookies['__Host-kelso_gw_host']}"
  assert forward_auth(visitor, MEALIE_HOST, app_cookie).status_code == 200

  gateway.store.set_totp(uid, pyotp.random_base32(), 0)
  page = f"/admin/domain-accounts/{uid}"
  assert "Reset password and 2FA" in check_page(admin, page).text
  password_link(admin, admin.post(f"{page}/password"))
  assert gateway.store.domain_account(uid)["active"]
  assert not gateway.store.domain_account(uid)["enrolled"]
  shown = check_page(admin, page).text
  assert "Not set yet" in shown and "while the account is deactivated" not in shown
  assert gateway.store.domain_account_sessions(uid) == []
  assert forward_auth(visitor, MEALIE_HOST, app_cookie).status_code == 302
  for password in (PASSWORD, "", "\0"):
    assert sign_in(visitor, password=password).status_code == 401
    changed = post(visitor, "/own/password", current=password, password="a" * 9)
    assert changed.headers["location"] == "/"


def test_a_password_link_works_only_while_its_account_is_active(
  gateway, admin, visitor
):
  gateway.throttle.limits = dict.fromkeys(gateway.throttle.limits, 100)
  uid = add_johnny(gateway)
  page = f"/admin/domain-accounts/{uid}"
  admin.post(f"{page}/active", data={"active": 0})
  sent = admin.post(f"{page}/password")
  shown = check_page(admin, sent.headers["location"]).text
  assert "The link does not work until you activate the account." in shown
  assert "does not work while the account is deactivated" in shown
  link = re.search(r'password-link">([^<]+)<', shown).group(1)

  unknown = visitor.get(f"{AUTH}/set-password?token=nope")
  for dead in (visitor.get(link), use_link(visitor, link, "my own choice")):
    assert (dead.status_code, dead.text) == (400, unknown.text)
  token = link.partition("token=")[2]
  store = gateway.store
  assert not asyncio.run(store.set_password(uid, "my own choice", link=token))
  assert not store.domain_account(uid)["active"]

  admin.post(f"{page}/active", data={"active": 1})
  assert use_link(visitor, link, "my own choice").status_code == 303
  assert sign_in(visitor, password="my own choice").status_code == 303


def test_two_uses_of_a_password_link_at_once_save_one_password(gateway):
  uid = add_johnny(gateway)
  link = gateway.store.new_password_link(uid)

  async def both():
    return await asyncio.gather(
      *(gateway.store.set_password(uid, f"password {i}", link=link) for i in range(2))
    )

  assert sorted(asyncio.run(both())) == [False, True]


def test_a_password_link_sets_only_its_own_accounts_password(gateway):
  johnny = add_johnny(gateway)
  maria = add_account(gateway.store, "maria", "Maria", PASSWORD)
  link = gateway.store.new_password_link(johnny)
  assert not asyncio.run(gateway.store.set_password(maria, "not hers", link=link))
  assert check(gateway, "maria", PASSWORD)
  assert gateway.store.password_link_account(link)["id"] == johnny


def test_guessing_password_links_is_throttled(gateway, visitor):
  codes = [visitor.get(f"{AUTH}/set-password?token={i}").status_code for i in range(4)]
  assert codes == [400, 400, 400, 429]


def test_a_password_link_needs_a_domain_to_open_on(gateway, admin):
  gateway.store.delete_domain("example.com")
  refused = admin.post("/admin/domain-accounts", data={"username": "johnny"})
  assert refused.status_code == 400 and "Add a domain on Settings" in refused.text
  assert gateway.store.domain_accounts() == []


def test_admin_adds_a_domain_account_grants_an_app_and_deletes_it(
  gateway, admin, visitor
):
  add_mealie(gateway, auth=False)
  add_wiki(gateway)
  assert (
    admin.post("/admin/domain-accounts", data={"username": "Bad Name"}).status_code
    == 400
  )
  made = admin.post("/admin/domain-accounts", data={"username": "johnny", "name": "J"})
  [user] = gateway.store.domain_accounts()
  uid = user["id"]
  link, first = password_link(admin, made), "first password"
  assert "Not set yet" in admin.get(f"/admin/domain-accounts/{uid}").text
  assert not check(gateway, "johnny", "")
  assert use_link(visitor, link, first).status_code == 303
  assert check(gateway, "johnny", first)
  accounts = check_page(admin, "/admin/domain-accounts")
  assert f'href="/admin/domain-accounts/{uid}"' in accounts.text

  grant = grant_body(MEALIE_HOST, uid, "any", "user") | {"app_account": "Łukasz"}
  assert "Latin-1" in admin.post("/api/grants", json=grant).json()["error"]
  wiki = grant | {"app": "net.klso.wiki", "host": "wiki.example.com"}
  assert admin.post("/api/grants", json=wiki | {"app_account": "x"}).status_code == 400
  granted = admin.post("/api/grants", json=grant | {"app_account": "family"})
  assert granted.status_code == 201
  saved = granted.json()
  assert saved == grant | {"app_account": "family", "id": saved["id"]}
  assert [dict(g) for g in grants_of(gateway.store, uid)] == [
    saved | {"all_accounts": 0}
  ]
  page = check_page(admin, f"/admin/domain-accounts/{uid}").text
  assert "js/change.js" in page
  assert "as <b>family</b>" in page and "password-link" not in page

  sign_in(visitor, password=first)
  assert len(gateway.store.domain_account_sessions(uid)) == 1

  assert admin.delete(f"/api/grants/{saved['id']}").status_code == 200
  assert grants_of(gateway.store, uid) == []
  grant_account(gateway.policy, MEALIE, "mealie.example.com", uid, None)
  admin.post(f"/admin/domain-accounts/{uid}/delete")
  assert gateway.store.domain_accounts() == [] and grants_of(gateway.store, uid) == []
  assert admin.get(f"/admin/domain-accounts/{uid}").status_code == 404


def test_a_deactivated_domain_account_is_signed_out_and_cannot_sign_in(
  gateway, admin, visitor
):
  uid = add_johnny(gateway)
  sign_in(visitor)
  admin.post(f"/admin/domain-accounts/{uid}/active", data={"active": 0})
  assert gateway.store.domain_account_sessions(uid) == [] and grants_of(
    gateway.store, uid
  )
  assert sign_in(visitor).status_code == 401
  assert "deactivated" in admin.get("/admin/domain-accounts").text
  admin.post(f"/admin/domain-accounts/{uid}/active", data={"active": 1})
  assert sign_in(visitor).status_code == 303


def test_an_app_off_the_internet_takes_no_sign_in_or_link_from_there(gateway, visitor):
  asked_kelsod = []
  gateway.kelsod._transport = lambda method, path, payload=None, timeout=5: (
    asked_kelsod.append(payload) or {"headers": {"X-Forwarded-User": "steve"}}
  )
  uid = add_johnny(gateway)
  gateway.policy.delete(gateway.store.grant_like(MEALIE, MEALIE_HOST, uid, "any")["id"])
  grant_account(gateway.policy, MEALIE, MEALIE_HOST, uid, "steve", scope="lan")
  start = forward_auth(visitor, MEALIE_HOST)
  data = {"username": "johnny", "password": PASSWORD} | asked(start)
  internet = HEADERS | INTERNET

  refused = visitor.post(f"{AUTH}/domain-sign-in", data=data, headers=internet)
  assert refused.status_code == 400
  sent = visitor.post(f"{AUTH}/domain-sign-in", data=data, headers=HEADERS)
  assert sent.status_code == 303
  callback = sent.headers["location"]
  cookie = {"cookie": state_cookie(start)}
  linked = visitor.get(callback, headers=cookie | INTERNET)
  assert linked.status_code == 403 and "set-cookie" not in linked.headers
  for path in ("/.kelso/callback", "/.kelso/handoff"):
    assert (
      visitor.get(f"https://{MEALIE_HOST}{path}", headers=INTERNET).status_code == 403
    )
  assert asked_kelsod == []
  assert visitor.get(callback, headers=cookie).status_code == 302


def test_wrong_passwords_from_the_internet_lock_domain_sign_in_down(
  gateway, visitor, fake_frontend
):
  uid = add_johnny(gateway)
  gateway.store.set_totp(uid, pyotp.random_base32(), 0)

  def sign_in_from(address, password=PASSWORD):
    data = {"username": "johnny", "password": password}
    headers = HEADERS | sent_from(address)
    return visitor.post(f"{AUTH}/domain-sign-in", data=data, headers=headers)

  for address in ("203.0.113.1", "203.0.113.2"):
    wrong = sign_in_from(address, "wrong")
    assert wrong.status_code == 401 and wrong.headers["kelso-gw-count"] == "1"
  elsewhere = {"origin": "https://evil.example"} | sent_from("203.0.113.2")
  form = visitor.post(f"{AUTH}/domain-sign-in", data={}, headers=elsewhere)
  assert form.status_code == 403 and "kelso-gw-count" not in form.headers
  fake_frontend.denied = {"sign-in": LOCKDOWN_AT}
  asyncio.run(gateway.sync_frontend())
  locked = sign_in_from("203.0.113.3")
  assert locked.status_code == 429 and "Try again in" in locked.text
  assert locked.headers["kelso-gw-count"] == "0"
  metrics = TestClient(gateway.metrics_app).get("/metrics").text.splitlines()
  assert 'gw_throttled_total{app="domain sign-in"} 1' in metrics
  assert sign_in_from("10.0.0.10").status_code == 303
  asyncio.run(gateway.push())
  assert fake_frontend.config["lockdowns"] == {}


@pytest.mark.parametrize(
  "routes, app_account, opens, others",
  [
    ({"recipes": ("kitchen", None, True)}, None, "recipes/", []),
    (
      {"admin-notes": ("admin", None, True), "notes": ("main", None, True)},
      None,
      "notes/",
      ["admin-notes/"],
    ),
    (
      {"notes": ("main", "header", False), "pad": ("pad", "header", True)},
      "steve",
      "pad/",
      [],
    ),
    (
      {"music": ("music", None, True), "tv": ("tv", "header", True)},
      "steve",
      None,
      ["music/", "tv/"],
    ),
    ({"notes": ("main", "header", False)}, "steve", None, []),
  ],
)
def test_an_app_card_opens_main_or_the_only_route_the_account_can_use(
  gateway, visitor, routes, app_account, opens, others
):
  for sub, (name, kind, _granted) in routes.items():
    sign_in = None if kind is None else {"kind": kind}
    gateway.store.put_route(
      f"{sub}.example.com",
      "a.b.notes",
      "example.com",
      "10.0.0.5",
      80,
      "http",
      sign_in,
      "kelso",
      name,
    )
  app = gateway.routes.loaded()["a.b.notes"]
  uid = add_johnny(gateway, app_account=False)
  store = gateway.store
  for host, route in app.routes.items():
    sub = host.removesuffix(".example.com")
    if routes[sub][2]:
      grant_account(
        gateway.policy,
        app.id,
        host,
        uid,
        app_account if route.sign_in.signs_in_as_account else None,
      )
  card = app_card(
    app,
    lambda app, host: gateway.policy.browses(
      app, host, network=Network.LAN, account=uid
    ),
  )
  if not opens and not others:
    assert card is None
    return

  def url(path):
    return "https://" + path.replace("/", ".example.com/", 1)

  assert (card.opens and card.opens.url) == (opens and url(opens))
  assert [link.url for link in card.others] == [url(path) for path in others]

  token, _ = store.new_visitor_session("10.0.0.9", "", uid)
  cookie = {"cookie": f"{gateway.web.visitor_cookie}={token}"}
  page = visitor.get(f"{AUTH}/", headers=cookie).text
  assert re.findall(r'class="(?:app-main|out)" href="(.*?)"', page) == [
    link.url for link in (card.opens, *card.others) if link
  ]
  assert ("Ask whoever runs" in page) == (not opens and not others)
  linked = card.opens and card.opens.app_account
  shown = [f"as {linked}"] if linked else []
  assert re.findall(r'<span class="muted">(.*?)</span>', page) == shown


def test_an_app_account_is_not_sent_when_the_auth_gateway_is_off(gateway):
  add_mealie(gateway, auth=False)
  app = gateway.routes.loaded()[MEALIE]
  card = app_card(
    app, lambda app, host: gateway.policy.browses(app, host, network=Network.LAN)
  )
  assert card.opens.url == f"https://{MEALIE_HOST}/" and card.opens.app_account is None


def test_icons_are_only_for_apps_the_visitor_may_use(gateway, visitor):
  uid = add_johnny(gateway)
  store = gateway.store
  add_wiki(gateway)
  gateway.app_icon = lambda app_id: ("image/png", b"png")
  assert visitor.get(f"{AUTH}/icons/{MEALIE}").status_code == 404
  token, _ = store.new_visitor_session("10.0.0.9", "", uid)
  cookie = {"cookie": f"{gateway.web.visitor_cookie}={token}"}

  def icon(app, host=AUTH):
    return visitor.get(f"{host}/icons/{app}", headers=cookie)

  assert icon(MEALIE).content == b"png"
  assert icon(MEALIE).headers["content-security-policy"].startswith("sandbox;")
  assert icon("net.klso.wiki").status_code == 404
  assert icon(MEALIE, f"https://{MEALIE_HOST}").status_code == 404


@pytest.mark.parametrize("end", ["reset_password", "delete_domain_account"])
def test_an_account_reset_or_deleted_as_it_signs_in_gets_no_session(
  gateway, visitor, monkeypatch, end
):
  uid = add_johnny(gateway)

  async def meanwhile(started):
    getattr(gateway.store, end)(uid)

  monkeypatch.setattr(web, "steady", meanwhile)
  assert sign_in(visitor).status_code == 401
  assert gateway.store.q("SELECT * FROM visitor_sessions") == []


def test_an_admins_reset_outlives_a_change_the_visitor_had_begun(
  gateway, visitor, monkeypatch
):
  store = gateway.store
  aid = add_account(store, "jo", "Jo", PASSWORD)
  assert post(visitor, "/domain-sign-in", username="jo", password=PASSWORD).is_redirect
  hashed = db._hash

  async def reset_meanwhile(value):
    done = await hashed(value)
    store.reset_password(aid)
    return done

  monkeypatch.setattr(db, "_hash", reset_meanwhile)
  sent = post(visitor, "/own/password", current=PASSWORD, password="the visitor's")

  assert sent.headers["location"] == "/"
  assert not check(gateway, "jo", "the visitor's")


@pytest.mark.parametrize(
  "kind, app_account, status",
  [
    ("header", "Łukasz", 400),
    ("header", "José", 201),
    ("session", "Łukasz", 201),
    ("session", "a\x0bb", 400),
  ],
)
def test_admin_takes_only_an_account_the_app_can_be_told(
  gateway, admin, kind, app_account, status
):
  sign_in = {"kind": kind, "header_names": []}
  gateway.store.put_route(
    "a.example.com",
    "net.klso.a",
    "example.com",
    "127.0.0.1",
    41003,
    "http",
    sign_in,
    "kelso",
  )
  uid = add_account(gateway.store, "jo", "Jo", PASSWORD)
  grant = grant_body("a.example.com", uid, "any", "user", app="net.klso.a")
  sent = admin.post("/api/grants", json=grant | {"app_account": app_account})
  assert sent.status_code == status


def test_visitor_cards_only_link_to_published_hosts_on_the_internet(gateway):
  store = gateway.store
  for sub, name in [("notes", "main"), ("admin-notes", "admin")]:
    store.put_route(
      f"{sub}.example.com",
      "a.b.notes",
      "example.com",
      "10.0.0.5",
      80,
      "http",
      None,
      "kelso",
      name,
    )
  app = gateway.routes.loaded()["a.b.notes"]

  def card_for(lan):
    return app_card(
      app,
      lambda app, host: gateway.policy.browses(
        app, host, network=Network.LAN if lan else Network.INTERNET
      ),
    )

  for host in app.routes:
    set_network(gateway.policy, app.id, host, scope="lan", grant="pass")
  assert card_for(False) is None
  set_network(
    gateway.policy, app.id, "notes.example.com", scope="internet", grant="pass"
  )
  card = card_for(False)
  assert card.opens.host == "notes.example.com"
  assert not card.others
  assert card_for(True).others[0].host == "admin-notes.example.com"


def test_default_scrypt_cost_matches_production(monkeypatch):
  from conftest import DEFAULT_SCRYPT_N

  assert DEFAULT_SCRYPT_N == 2**14
  monkeypatch.setattr(db, "SCRYPT_N", DEFAULT_SCRYPT_N)
  salt = b"0123456789abcdef"
  h1 = db._scrypt("secret", salt)
  assert h1 == db._scrypt("secret", salt) and h1 != db._scrypt("other", salt)
