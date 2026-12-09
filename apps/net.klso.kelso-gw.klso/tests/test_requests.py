import json
import time


def line(path, entry="websecure", **more):
  entry = {"entryPointName": entry, "RequestPath": path, "RequestHost": "a.example.com"}
  return json.dumps(entry | {"DownstreamStatus": 200, "Duration": 2_000_000} | more)


def test_status_shows_new_requests_from_traefiks_access_log(gateway, admin):
  log = gateway.config.access_log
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
  gateway.store.q("UPDATE admin_sessions SET last_seen = ?", before)
  assert admin.get("/admin/status/requests").status_code == 200
  assert (
    gateway.store.one("SELECT last_seen FROM admin_sessions")["last_seen"] == before
  )
  assert admin.get("/admin/status/requests?after=-5").status_code == 422

  admin.post("/admin/sign-out")
  signed_out = admin.get("/admin/status/requests", follow_redirects=False)
  assert signed_out.status_code == 401 and signed_out.json() == {"error": "Signed out"}


def test_access_log_rotates_with_copy_truncate(tmp_path):
  import admin as admin_mod

  log = tmp_path / "access.log"
  assert not admin_mod.rotate_access_log(log, max_bytes=10, keep=2)

  log.write_text("short")
  assert not admin_mod.rotate_access_log(log, max_bytes=10, keep=2)
  assert log.read_text() == "short"

  for batch in ("first-batch-1", "second-batch-2", "third-batch-3"):
    log.write_text(batch)
    assert admin_mod.rotate_access_log(log, max_bytes=10, keep=2)
    assert log.read_text() == ""

  assert (tmp_path / "access.log.1").read_text() == "third-batch-3"
  assert (tmp_path / "access.log.2").read_text() == "second-batch-2"
  assert not (tmp_path / "access.log.3").exists()
  assert not (tmp_path / ".access.log.1.tmp").exists()
