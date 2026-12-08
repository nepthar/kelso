import db
import server
from conftest import MEALIE_SIGN_IN, add_mealie
from starlette.testclient import TestClient
from test_visitor import MEALIE_HOST, forward_auth, sign_in

import apps


def test_admin_link_is_single_use(gateway):
  client = TestClient(server.admin, base_url="https://gw.test", follow_redirects=False)
  token = db.new_admin_link()
  assert client.get(f"/admin/enter?token={token}").status_code == 303
  assert client.get("/admin").status_code == 200
  other = TestClient(server.admin, base_url="https://gw.test", follow_redirects=False)
  again = other.get(f"/admin/enter?token={token}")
  assert again.status_code == 401
  assert "kelso cmd kelso-gw admin-link" in again.text


def test_admin_needs_session(gateway):
  client = TestClient(server.admin, base_url="https://gw.test")
  assert client.get("/admin").status_code == 401


def test_admin_post_checks_origin(gateway, admin):
  add_mealie()
  data = {"app": "net.klso.mealie", "access": "gateway"}
  bad = admin.post("/admin/access", data=data, headers={"origin": "https://evil"})
  assert bad.status_code == 403
  assert db.access("net.klso.mealie") == "open"
  assert admin.post("/admin/access", data=data).status_code == 303
  assert db.access("net.klso.mealie") == "gateway"


def test_admin_adds_and_deletes_passcode(gateway, admin, visitor):
  add_mealie()
  admin.post("/admin/access", data={"app": "net.klso.mealie", "access": "gateway"})
  short = {"app": "net.klso.mealie", "name": "k", "passcode": "123", "account": ""}
  assert admin.post("/admin/passcodes", data=short).status_code == 400
  data = short | {"passcode": "123456", "account": "family"}
  assert admin.post("/admin/passcodes", data=data).status_code == 303
  page = admin.get("/admin").text
  assert "signs in as family" in page

  token, _ = sign_in(visitor)
  db.set_access("net.klso.gone", "own")
  page = admin.get("/admin").text
  assert "net.klso.mealie" in page
  assert "Not loaded" in page and "10.0.0.9" in page
  pid = db.passcodes()[0]["id"]
  assert admin.post(f"/admin/passcodes/{pid}/delete").status_code == 303
  assert (
    forward_auth(visitor, MEALIE_HOST, f"__Host-kelso_gw_host={token}").status_code
    == 302
  )


def test_admin_change_passcode_and_unloaded_app_refusal(gateway, admin):
  add_mealie()
  admin.post("/admin/access", data={"app": "net.klso.mealie", "access": "gateway"})
  admin.post(
    "/admin/passcodes",
    data={
      "app": "net.klso.mealie",
      "name": "k1",
      "passcode": "123456",
      "account": "family",
    },
  )
  admin.post(
    "/admin/passcodes",
    data={
      "app": "net.klso.mealie",
      "name": "k2",
      "passcode": "654321",
      "account": "admin",
    },
  )
  p1, _ = db.passcodes()

  assert (
    admin.post("/admin/passcodes/9999/change", data={"passcode": "abcdef"}).status_code
    == 400
  )
  assert (
    admin.post(
      f"/admin/passcodes/{p1['id']}/change", data={"passcode": "654321"}
    ).status_code
    == 400
  )
  assert (
    admin.post(
      f"/admin/passcodes/{p1['id']}/change", data={"passcode": "123456"}
    ).status_code
    == 303
  )
  assert (
    admin.post(
      "/admin/access", data={"app": "net.klso.unknown", "access": "gateway"}
    ).status_code
    == 400
  )


def test_route_api_auth_crud_and_conflicts(gateway, api):
  unauth = TestClient(server.admin, base_url="https://gw.test")
  assert unauth.get("/api/routes").status_code == 401

  payload = {
    "app": "net.klso.mealie",
    "domain": "example.com",
    "address": "127.0.0.1",
    "port": 41003,
    "scheme": "http",
    "sign_in": MEALIE_SIGN_IN,
  }
  assert api.put("/api/routes/mealie", json=payload).status_code == 200
  listed = api.get("/api/routes").json()
  assert listed["domain"] == "example.com"
  assert listed["auth_subdomain"] == "auth"
  assert len(listed["routes"]) == 1 and listed["routes"][0]["subdomain"] == "mealie"

  # Reserved sign-in host and foreign owners get 409; wrong domain gets 400.
  assert api.put("/api/routes/auth", json=payload).status_code == 409
  assert (
    api.put("/api/routes/mealie", json=payload | {"app": "net.klso.other"}).status_code
    == 409
  )
  assert (
    api.put("/api/routes/other", json=payload | {"domain": "wrong.com"}).status_code
    == 400
  )

  # Re-putting clears cached sign-in headers so rotated secrets take effect.
  apps.sign_in_cache[("net.klso.mealie", "family")] = {"headers": {}, "entry_path": ""}
  assert api.put("/api/routes/mealie", json=payload).status_code == 200
  assert apps.sign_in_cache == {}

  assert api.delete("/api/routes/mealie").status_code == 200
  assert api.get("/api/routes").json()["routes"] == []


def test_admin_adds_and_deletes_a_route_to_another_host(gateway, admin, api):
  data = {
    "subdomain": "TV.media",
    "address": "10.0.0.20",
    "port": "5001",
    "scheme": "https",
  }
  assert admin.post("/admin/routes", data=data).status_code == 303
  row = db.route("tv.media")
  assert (row["app"], row["address"], row["port"]) == (
    "route:tv.media",
    "10.0.0.20",
    5001,
  )
  http = apps.traefik_config(db.all_access())["http"]
  assert http["services"]["route-tv-media-0"]["loadBalancer"] == {
    "servers": [{"url": "https://10.0.0.20:5001"}],
    "serversTransport": "gw-any-cert",
  }
  assert http["routers"]["route-tv-media-0"]["tls"] == {
    "certResolver": "dns",
    "domains": [{"main": "*.media.example.com"}],
  }
  assert "https://10.0.0.20:5001" in admin.get("/admin").text

  assert admin.post("/admin/routes", data=data).status_code == 400
  taken = api.put(
    "/api/routes/tv.media",
    json={
      "app": "net.klso.tv",
      "domain": "example.com",
      "address": "1.2.3.4",
      "port": 1,
    },
  )
  assert taken.status_code == 409

  db.set_access("route:tv.media", "gateway")
  assert (
    admin.post("/admin/routes/delete", data={"app": "route:tv.media"}).status_code
    == 303
  )
  assert db.route("tv.media") is None
  assert db.all_access() == {}


def test_admin_refuses_a_bad_route_and_leaves_kelso_routes_alone(gateway, admin):
  add_mealie()
  for bad in (
    {"subdomain": "a b", "address": "10.0.0.20", "port": "80"},
    {"subdomain": "auth", "address": "10.0.0.20", "port": "80"},
    {"subdomain": "mealie", "address": "10.0.0.20", "port": "80"},
    {"subdomain": "nas", "address": "http://x/", "port": "80"},
    {"subdomain": "nas", "address": "10.0.0.20", "port": "70000"},
  ):
    assert admin.post("/admin/routes", data=bad).status_code == 400
  admin.post("/admin/routes/delete", data={"app": "net.klso.mealie"})
  assert db.route("mealie") is not None
  assert "tls" not in apps.traefik_config({})["http"]["routers"]["net-klso-mealie-0"]


def test_options_are_kept_and_take_effect(gateway, admin):
  data = {
    "session_days": "3",
    "attempts_per_minute": "2",
    "attempts_per_minute_global": "9",
  }
  assert admin.post("/admin/options", data=data).status_code == 303
  assert db.settings == {k: int(v) for k, v in data.items()}
  db.connect(gateway / "gateway.db")
  assert db.settings["session_days"] == 3
  assert 'value="9"' in admin.get("/admin/options").text
  assert (
    admin.post("/admin/options", data=data | {"session_days": "0"}).status_code == 400
  )
  assert db.settings["session_days"] == 3
