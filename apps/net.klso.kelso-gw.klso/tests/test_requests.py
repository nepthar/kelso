import json
import time

import db
import server


def line(path, entry="websecure", **more):
  entry = {"entryPointName": entry, "RequestPath": path, "RequestHost": "a.example.com"}
  return json.dumps(entry | {"DownstreamStatus": 200, "Duration": 2_000_000} | more)


def test_status_shows_new_requests_from_traefiks_access_log(
  gateway, admin, tmp_path, monkeypatch
):
  log = tmp_path / "access.log"
  monkeypatch.setattr(server, "ACCESS_LOG", log)
  assert admin.get("/admin/status/requests").json() == {"rows": [], "next": 0}

  late = line("/late")
  log.write_text(
    line("/recipes?code=secret") + "\n" + line("/admin", "admin") + "\n" + late[:9]
  )
  first = admin.get("/admin/status/requests").json()
  assert [(r["path"], r["ms"]) for r in first["rows"]] == [("/recipes", 2)]

  with log.open("a") as f:
    f.write(late[9:] + "\n" + line("/next") + "\n")
  after = admin.get(f"/admin/status/requests?after={first['next']}").json()
  assert [r["path"] for r in after["rows"]] == ["/late", "/next"]

  log.write_text(line("/emptied") + "\n")
  again = admin.get(f"/admin/status/requests?after={after['next']}").json()
  assert [r["path"] for r in again["rows"]] == ["/emptied"]


def test_asking_for_requests_is_not_the_admin_using_the_page(gateway, admin):
  before = time.time() - 100
  db.q("UPDATE admin_sessions SET last_seen = ?", before)
  assert admin.get("/admin/status/requests").status_code == 200
  assert db.one("SELECT last_seen FROM admin_sessions")["last_seen"] == before
  assert admin.get("/admin/status/requests?after=-5").status_code == 422

  admin.post("/admin/sign-out")
  signed_out = admin.get("/admin/status/requests", follow_redirects=False)
  assert signed_out.status_code == 401 and signed_out.json() == {"error": "Signed out"}
