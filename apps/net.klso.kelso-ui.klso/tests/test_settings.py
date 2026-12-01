import json
import re

import stripes
import web
from conftest import SETTINGS


def test_an_id_draws_its_own_stripes():
  assert stripes.colors("beef") == stripes.colors("beef")
  assert stripes.colors("beef") != stripes.colors("cafe")
  assert stripes.colors("") == stripes.colors("")
  for n in range(200):
    three = stripes.colors(f"id-{n}")
    assert len(set(three)) == 3
    assert all(re.fullmatch(r"#[0-9a-f]{6}", c) for c in three)


def test_the_stripes_differ_in_lightness_and_yellow_is_lightest():
  for n in range(200):
    stripes_ = stripes.palette(f"id-{n}")
    by_light = sorted(stripes_)
    assert by_light[1][0] - by_light[0][0] > 0.05
    assert by_light[2][0] - by_light[1][0] > 0.05
    warmest = max(stripes._warmth(hue) for _, _, hue in stripes_)
    assert stripes._warmth(by_light[2][2]) == warmest


def test_a_color_no_screen_shows_gives_up_chroma():
  # A light, very vivid blue is outside sRGB.
  assert not stripes._shows(stripes._srgb(0.76, 0.3, 264))
  fitted = stripes._hex(0.76, 0.3, 264)
  assert fitted == stripes._hex(0.76, 0.4, 264)
  assert fitted != stripes._hex(0.76, 0.05, 264)


def test_every_framed_page_links_the_stripes(client, fake):
  text = client.get("/volumes").text
  link = re.search(
    r'<link rel="stylesheet" href="(/stripes\.css\?v=[0-9a-f]{18})">', text
  )
  assert link and '<div class="stripes" aria-hidden="true"></div>' in text
  # No inline style anywhere: the policy refuses it.
  assert " style=" not in text and "<style" not in text
  css = client.get(link[1])
  assert css.headers["content-type"].startswith("text/css")
  one, two, three = stripes.colors(web.INSTANCE_ID)
  assert css.text.strip() == (
    f":root {{ --stripe-1: {one}; --stripe-2: {two}; --stripe-3: {three}; }}"
  )


def test_the_stripes_do_not_spend_the_rate_limit(client, fake):
  assert all(client.get("/stripes.css").status_code == 200 for _ in range(40))
  assert client.get("/host").status_code == 200


def test_a_theme_is_saved_and_linked_everywhere(client, fake):
  assert "/static/themes/light.css?v=" in client.get("/volumes").text
  response = client.post("/settings", data={"theme": "dark"})
  assert response.headers["location"] == "/settings?ok=Saved"
  assert json.loads(SETTINGS.read_text()) == {"theme": "dark"}
  assert "/static/themes/dark.css?v=" in client.get("/volumes").text
  assert "/static/themes/dark.css?v=" in client.get("/login").text


def test_the_sidebar_switches_the_theme_and_comes_back(client, fake):
  text = client.get("/volumes").text
  assert '<input type="hidden" name="next" value="/volumes">' in text
  assert '<button type="submit" name="theme" value="dark">Dark</button>' in text
  response = client.post("/settings", data={"theme": "dark", "next": "/volumes"})
  assert response.headers["location"] == "/volumes"
  assert 'name="theme" value="light">Light</button>' in client.get("/volumes").text
  away = client.post("/settings", data={"theme": "light", "next": "//evil.test"})
  assert away.headers["location"] == "/settings?ok=Saved"


def test_a_theme_that_does_not_exist_is_refused(client, fake):
  form = {"theme": "../kelso"}
  assert "err=" in client.post("/settings", data=form).headers["location"]
  assert not SETTINGS.exists()


def test_a_bad_settings_file_is_named_and_never_breaks_a_page(client, fake):
  SETTINGS.write_text("{not json")
  assert "/static/themes/light.css?v=" in client.get("/login").text
  text = client.get("/settings").text
  assert "is not a settings file" in text
  client.post("/settings", data={"theme": "dark"})
  assert json.loads(SETTINGS.read_text()) == {"theme": "dark"}
