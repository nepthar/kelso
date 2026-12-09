import re
import time

import db
from conftest import add_mealie, add_wiki
from test_visitor import AUTH, MEALIE_HOST, forward_auth

import apps

MEALIE = "net.klso.mealie"
PASSWORD = "long enough"
HEADERS = {"origin": AUTH, "x-forwarded-for": "10.0.0.9"}


def add_johnny(account="steve"):
  add_mealie()
  db.set_access(MEALIE, "passcode")
  db.add_user("johnny", "Johnny", PASSWORD)
  uid = db.check_user("johnny", PASSWORD)["id"]
  if account is not False:
    db.put_grant(uid, MEALIE, account)
  return uid


def sign_in(client, username="johnny", password=PASSWORD, **extra):
  data = {"username": username, "password": password} | extra
  return client.post(f"{AUTH}/account/sign-in", data=data, headers=HEADERS)


def post(client, path, **data):
  return client.post(f"{AUTH}{path}", data=data, headers=HEADERS)


def test_a_user_signs_in_and_sees_their_apps(gateway, visitor):
  add_johnny()
  signed_out = visitor.get(f"{AUTH}/")
  assert 'name="username"' in signed_out.text
  assert "Welcome to example.com" in signed_out.text

  assert sign_in(visitor, password="wrong").status_code == 401
  assert sign_in(visitor, "Johnny@example.com").status_code == 303
  home = visitor.get(f"{AUTH}/")
  assert f'href="https://{MEALIE_HOST}/"' in home.text and "as steve" in home.text

  assert post(visitor, "/sign-out").status_code == 303
  assert 'name="username"' in visitor.get(f"{AUTH}/").text


def test_a_grant_signs_the_user_in_to_the_app_as_its_account(
  gateway, visitor, monkeypatch
):
  monkeypatch.setattr(
    apps,
    "_kelsod",
    lambda method, path, payload=None, timeout=5: {
      "headers": {"X-Forwarded-User": payload["account"]},
      "entry_path": "/login?redirect=${return_path}",
    },
  )
  uid = add_johnny()
  location = forward_auth(visitor, MEALIE_HOST).headers["location"]
  assert 'name="username"' in visitor.get(location).text
  ret = f"https://{MEALIE_HOST}/recipes?x=1"
  sent = sign_in(visitor, app=MEALIE, **{"return": ret})
  assert sent.status_code == 303
  linked = visitor.get(sent.headers["location"])
  assert (
    linked.headers["location"]
    == f"https://{MEALIE_HOST}/login?redirect=%2Frecipes%3Fx%3D1"
  )
  token = linked.cookies["__Host-kelso_gw_host"]
  cookie = f"__Host-kelso_gw_host={token}"
  allowed = forward_auth(visitor, MEALIE_HOST, cookie)
  assert allowed.status_code == 200
  assert allowed.headers["x-forwarded-user"] == "steve"

  # Already signed in to the domain: the next app needs no typing.
  again = visitor.get(location)
  assert again.status_code == 303 and "/.kelso/callback" in again.headers["location"]

  db.delete_grant(uid, MEALIE)
  assert forward_auth(visitor, MEALIE_HOST, cookie).status_code == 302
  assert visitor.get(location).status_code == 403


def test_a_user_without_a_grant_is_unauthorized_and_gets_no_passcode(gateway, visitor):
  add_johnny(account=False)
  db.add_passcode(MEALIE, "kitchen", "123456", None)
  ret = f"https://{MEALIE_HOST}/"
  refused = sign_in(visitor, app=MEALIE, **{"return": ret})
  assert refused.status_code == 403
  assert "has not been granted access" in refused.text
  data = {"app": MEALIE, "return": ret, "passcode": "123456"}
  assert visitor.post(f"{AUTH}/sign-in", data=data, headers=HEADERS).status_code == 403


def test_wrong_passwords_are_limited(gateway, visitor):
  add_johnny()
  for _ in range(3):
    assert sign_in(visitor, password="wrong").status_code == 401
  assert sign_in(visitor).status_code == 429


def test_a_user_changes_their_own_account(gateway, visitor):
  uid = add_johnny()
  _, phone = db.new_visitor_session("10.0.0.7", "Firefox/1", uid)
  sign_in(visitor)
  assert "10.0.0.7" in visitor.get(f"{AUTH}/").text

  post(visitor, "/account/profile", name="John", email="j@example.com")
  assert db.user(uid)["email"] == "j@example.com"
  assert post(visitor, "/account/profile", email="nope").status_code == 400

  assert post(visitor, "/account/password", current="x", password="a" * 9).status_code
  assert db.check_user("johnny", PASSWORD)
  changed = post(visitor, "/account/password", current=PASSWORD, password="a" * 9)
  assert changed.status_code == 303
  assert db.check_user("johnny", "a" * 9)
  assert [s["id"] for s in db.user_sessions(uid)] != [phone]
  assert len(db.user_sessions(uid)) == 1
  assert "johnny" in visitor.get(f"{AUTH}/").text


def test_a_user_ends_another_browser_but_not_someone_elses(gateway, visitor):
  uid = add_johnny()
  db.add_user("maria", "", PASSWORD)
  _, phone = db.new_visitor_session("10.0.0.7", "Firefox/1", uid)
  _, hers = db.new_visitor_session(
    "10.0.0.8", "Firefox/1", db.check_user("maria", PASSWORD)["id"]
  )
  sign_in(visitor)
  post(visitor, f"/account/sessions/{hers}/end")
  post(visitor, f"/account/sessions/{phone}/end")
  assert db.visitor_session_by_id(hers) and not db.visitor_session_by_id(phone)


def test_a_users_own_timeout_ends_their_session_sooner(gateway, visitor):
  uid = add_johnny()
  sign_in(visitor)
  assert post(visitor, "/account/timeout", hours="5").status_code == 400
  assert post(visitor, "/account/timeout", hours="1").status_code == 303
  db.q("UPDATE visitor_sessions SET last_seen = ?", time.time() - 3700)
  assert db.user_sessions(uid) == []
  assert 'name="username"' in visitor.get(f"{AUTH}/").text


def new_password(page):
  return re.search(r'new-password">([^<]+)<', page.text).group(1)


def test_admin_adds_a_user_grants_an_app_and_deletes_them(gateway, admin, visitor):
  add_mealie()
  add_wiki()
  assert admin.post("/admin/users", data={"username": "Bad Name"}).status_code == 400
  made = admin.post("/admin/users", data={"username": "johnny", "name": "J"})
  [user] = db.users()
  uid = user["id"]
  assert db.check_user("johnny", new_password(made))
  assert f'href="/admin/users/{uid}"' in admin.get("/admin/users").text

  grant = {"user": uid, "app": MEALIE, "account": "nobody"}
  assert "no account named nobody" in admin.post("/admin/grants", data=grant).text
  wiki = {"user": uid, "app": "net.klso.wiki", "account": "x"}
  assert admin.post("/admin/grants", data=wiki).status_code == 400
  assert admin.post("/admin/grants", data=grant | {"account": "family"}).status_code
  assert [dict(g) for g in db.user_grants(uid)] == [
    {"user_id": uid, "app": MEALIE, "account": "family"}
  ]
  page = admin.get(f"/admin/users/{uid}").text
  assert "access is pass" in page and "new-password" not in page

  sign_in(visitor, password=new_password(made))
  assert len(db.user_sessions(uid)) == 1
  reset = admin.post(f"/admin/users/{uid}/password")
  assert db.user_sessions(uid) == []
  assert not db.check_user("johnny", new_password(made))
  assert db.check_user("johnny", new_password(reset))

  admin.post("/admin/grants/delete", data={"user": uid, "app": MEALIE})
  assert db.user_grants(uid) == []
  db.put_grant(uid, MEALIE, None)
  admin.post(f"/admin/users/{uid}/delete")
  assert db.users() == [] and db.grants() == []
  assert admin.get(f"/admin/users/{uid}").status_code == 404


def test_a_deactivated_user_is_signed_out_and_cannot_sign_in(gateway, admin, visitor):
  uid = add_johnny()
  sign_in(visitor)
  admin.post(f"/admin/users/{uid}/active", data={"active": 0})
  assert db.user_sessions(uid) == [] and db.user_grants(uid)
  assert sign_in(visitor).status_code == 401
  assert "deactivated" in admin.get("/admin/users").text
  admin.post(f"/admin/users/{uid}/active", data={"active": 1})
  assert sign_in(visitor).status_code == 303
