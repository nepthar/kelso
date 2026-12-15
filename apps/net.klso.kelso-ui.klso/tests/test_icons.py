import fakekelsod
from pages import appicons
from presentation import STATIC

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1"/></svg>'
DRAWN = (STATIC / "icons" / "app.svg").read_bytes()


def test_an_apps_icon_is_what_kelsod_finds(client, fake, monkeypatch):
  monkeypatch.setitem(fakekelsod.RAW, "/apps/mealie/icon", ("image/png", b"png"))
  response = client.get("/icons/mealie")
  assert response.status_code == 200
  assert response.headers["content-type"] == "image/png"
  assert response.content == b"png"
  assert fake.gets == ["/apps/mealie/icon"]


def test_no_icon_from_kelsod_is_the_drawn_one(client, fake):
  response = client.get("/icons/mealie")
  assert response.headers["content-type"] == "image/svg+xml"
  assert response.content == DRAWN


def test_kelsod_not_answering_is_the_drawn_icon(client, fake):
  fake.fail = "down"
  assert client.get("/icons/mealie").content == DRAWN


def test_only_an_image_from_kelsod_is_served(client, fake, monkeypatch):
  monkeypatch.setitem(fakekelsod.RAW, "/apps/mealie/icon", ("text/html", b"<html>"))
  assert client.get("/icons/mealie").content == DRAWN


def test_what_an_app_sends_may_not_run_when_opened_directly(client, fake, monkeypatch):
  monkeypatch.setitem(fakekelsod.RAW, "/apps/mealie/icon", ("image/svg+xml", SVG))
  headers = client.get("/icons/mealie").headers
  assert headers["content-security-policy"].startswith("sandbox;")
  assert headers["x-content-type-options"] == "nosniff"


def test_icons_need_a_session(anon, fake):
  assert anon.get("/icons/mealie").status_code == 303


def test_a_page_of_icons_does_not_spend_the_rate_limit(client, fake):
  assert all(client.get("/icons/mealie").status_code == 200 for _ in range(40))
  assert client.get("/host").status_code == 200


def test_this_app_draws_its_own_icon_without_asking_kelsod(client, fake, monkeypatch):
  monkeypatch.setattr(appicons, "SELF_ID", "kelso-ui")
  response = client.get("/icons/kelso-ui")
  assert response.headers["content-type"] == "image/svg+xml"
  assert b"<path" in response.content
  assert fake.gets == []
