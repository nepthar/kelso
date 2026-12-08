import stat

import db
import server
import tls
from conftest import MEALIE, add_app
from starlette.testclient import TestClient
from test_visitor import forward_auth, sign_in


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
  add_app(gateway, "mealie", MEALIE)
  data = {"app": "net.klso.mealie", "access": "gateway"}
  bad = admin.post("/admin/access", data=data, headers={"origin": "https://evil"})
  assert bad.status_code == 403
  assert db.access("net.klso.mealie") == "open"
  assert admin.post("/admin/access", data=data).status_code == 303
  assert db.access("net.klso.mealie") == "gateway"


def test_admin_adds_and_deletes_passcode(gateway, admin, visitor):
  add_app(gateway, "mealie", MEALIE)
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
    forward_auth(visitor, "mealie.local", f"kelso_gw_host={token}").status_code == 302
  )


def test_admin_change_passcode_and_unloaded_app_refusal(gateway, admin, visitor):
  add_app(gateway, "mealie", MEALIE)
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


def test_tls_key_permissions_and_reuse(tmp_path):
  cert, key = tls.ensure(tmp_path / "tls")
  assert stat.S_IMODE(key.stat().st_mode) == 0o600
  before = cert.read_bytes()
  tls.ensure(tmp_path / "tls")
  assert cert.read_bytes() == before
