import ssl
import threading
import urllib.error
import urllib.request
from email.message import Message
from urllib.request import Request

import pytest
from fastapi.testclient import TestClient

from kelso.daemon.api import create_app
from kelso.daemon.app_api import create_app_api
from kelso.jobs import JobRunner
from kelso.lib import icon
from kelso.lib.config import load_config
from kelso.lib.kelso import KelsoCtx

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1"/></svg>'
ICO = b"\x00\x00\x01\x00icon"
PNG = b"\x89PNG\r\n\x1a\nrest"

MANIFEST = """\
[app]
version = "0.1.0"
network_mode = "open"

[config]
subdomain = { default = "probe" }

[run.main]
image = "alpine:latest"

[run.main.routes]
admin = { port = "9090", scheme = "https" }
main  = { port = "8080" }
"""


class Site:
  """What an app answers: a url's path -> (content type, body), or a redirect."""

  def __init__(self, monkeypatch):
    self.files = {}
    self.hits = []
    self.down = False
    monkeypatch.setattr(icon, "_get", self.get)

  def get(self, url, deadline):
    self.hits.append(url)
    if self.down:
      raise icon.Unreachable
    path = url.split("://", 1)[1].partition("/")[2]
    kind, body = self.files.get("/" + path, (None, b""))
    return (kind, body, url) if kind else None


@pytest.fixture
def site(monkeypatch):
  return Site(monkeypatch)


@pytest.fixture
def probe(kelso_env):
  bundle = kelso_env.root / "repos" / "local" / "probe.klso"
  bundle.mkdir()
  (bundle / "manifest.toml").write_text(MANIFEST)
  assert kelso_env.run("load", "probe").returncode == 0
  return kelso_env.run_root / "probe"


def _ctx():
  return KelsoCtx(load_config())


def _icon():
  return icon.app_icon("probe", _ctx())


def _origin():
  ctx = _ctx()
  return icon.app_origin(ctx.loaded_spec("probe"), ctx)


def test_the_main_routes_host_port_is_asked_and_icon_svg_comes_first(probe, site):
  site.files = {"/icon.svg": ("image/svg+xml", SVG), "/favicon.ico": ("x", ICO)}
  origin = _origin()
  assert origin.startswith("http://127.0.0.1:")
  assert _icon() == ("image/svg+xml", SVG)
  assert site.hits == [origin + "/icon.svg"]
  assert (probe / "icon.svg").read_bytes() == SVG


def test_an_ipv6_route_address_is_bracketed(probe, kelso_env):
  kelso_env.set_route_address("::1")
  assert _origin().startswith("http://[::1]:")


def test_favicon_ico_is_next(probe, site):
  site.files = {"/favicon.ico": ("image/x-icon", ICO)}
  assert _icon() == ("image/x-icon", ICO)
  assert (probe / "icon.ico").exists()


def test_a_found_icon_is_never_looked_for_again(probe, site):
  site.files = {"/icon.svg": ("image/svg+xml", SVG)}
  _icon()
  site.files = {}
  assert _icon() == ("image/svg+xml", SVG)
  assert len(site.hits) == 1


def test_an_app_that_answers_with_no_icon_is_not_asked_again(probe, site):
  assert _icon() is None
  hits = len(site.hits)
  assert (probe / icon.MISSED).exists()
  site.files = {"/icon.svg": ("image/svg+xml", SVG)}
  assert _icon() is None
  assert len(site.hits) == hits


def test_an_app_that_cannot_be_reached_is_asked_again(probe, site):
  site.down = True
  assert _icon() is None
  assert list(probe.glob("icon.*")) == []
  site.down = False
  site.files = {"/icon.svg": ("image/svg+xml", SVG)}
  assert _icon() == ("image/svg+xml", SVG)


def test_loading_again_drops_what_was_kept(probe, site, kelso_env):
  site.files = {"/icon.svg": ("image/svg+xml", SVG)}
  _icon()
  assert kelso_env.run("load", "probe").returncode == 0
  assert list(probe.glob("icon.*")) == []
  site.files = {}
  _icon()
  assert (probe / icon.MISSED).exists()
  assert kelso_env.run("load", "probe").returncode == 0
  assert list(probe.glob("icon.*")) == []


def test_a_server_that_labels_any_page_an_image_is_not_believed(probe, site):
  text = b'Hello from the server listening on the "main" route!'
  site.files = {
    "/icon.svg": ("image/svg+xml", text),
    "/favicon.ico": ("image/x-icon", text),
    "/": ("text/plain", text),
  }
  assert _icon() is None


def test_an_icon_is_kept_as_what_it_is_not_what_it_was_labelled(probe, site):
  site.files = {"/icon.svg": ("image/svg+xml", PNG)}
  assert _icon() == ("image/png", PNG)
  assert (probe / "icon.png").exists()


def test_a_page_is_read_for_its_icon_link_on_the_same_origin_only(probe, site):
  origin = _origin()
  site.files = {
    "/": (
      "text/html",
      b'<html><head><base href="/manage/">'
      b'<link rel="icon" href="http://elsewhere.test/fav.png">'
      b'<link rel="shortcut icon" href="img/fav.png?v=2"></head></html>',
    ),
    "/manage/img/fav.png?v=2": ("image/png", PNG),
  }
  assert _icon() == ("image/png", PNG)
  assert not any("elsewhere" in url for url in site.hits)
  assert site.hits[-1] == origin + "/manage/img/fav.png?v=2"


@pytest.mark.parametrize(
  "body, kind",
  [
    (PNG, "image/png"),
    (b"\xff\xd8\xff\xe0rest", "image/jpeg"),
    (b"GIF89arest", "image/gif"),
    (ICO, "image/x-icon"),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
    (SVG, "image/svg+xml"),
    (b'\xef\xbb\xbf<?xml version="1.0"?>\n<!-- x -->\n<svg>', "image/svg+xml"),
    (b"<html><body><svg></svg></body></html>", None),
    (b"Hello", None),
    (b"", None),
  ],
)
def test_an_icon_is_known_by_its_bytes(body, kind):
  assert icon.image_kind(body) == kind


def test_icon_fetches_alone_skip_certificate_checks():
  assert icon._tls.verify_mode == ssl.CERT_NONE
  assert ssl.create_default_context().verify_mode == ssl.CERT_REQUIRED


def test_a_redirect_is_followed_only_within_the_app():
  request = Request("http://127.0.0.1:41000/favicon.ico")
  handler = icon._SameOrigin()
  assert handler.redirect_request(request, None, 302, "", {}, "http://x.test/") is None
  assert (
    handler.redirect_request(request, None, 302, "", {}, "http://127.0.0.1:41001/a.ico")
    is None
  )
  moved = handler.redirect_request(
    request, None, 302, "", {}, "http://127.0.0.1:41000/static/a.ico"
  )
  assert moved.full_url == "http://127.0.0.1:41000/static/a.ico"


@pytest.mark.parametrize("api", ["app", "admin"])
def test_both_the_app_and_admin_apis_serve_it(probe, site, api):
  site.files = {"/icon.svg": ("image/svg+xml", SVG)}
  if api == "app":
    client = TestClient(create_app_api(_ctx))
  else:
    client = TestClient(create_app(_ctx, JobRunner(_ctx)))
  response = client.get("/apps/probe/icon")
  assert response.status_code == 200
  assert response.headers["content-type"] == "image/svg+xml"
  assert response.content == SVG
  for missing in ("nope", "a b", "..", "probe@x"):
    assert client.get(f"/apps/{missing}/icon").status_code == 404
  site.files = {}
  (probe / "icon.svg").unlink()
  assert client.get("/apps/probe/icon").status_code == 404
  assert client.get("/apps/probe/icon").status_code == 404


def test_icons_are_sandboxed_when_opened_from_kelsod(probe, site):
  site.files = {"/icon.svg": ("image/svg+xml", b"<svg onload='alert(1)'></svg>")}
  for client in (
    TestClient(create_app_api(_ctx)),
    TestClient(create_app(_ctx, JobRunner(_ctx))),
  ):
    headers = client.get("/apps/probe/icon").headers
    assert headers["content-security-policy"].startswith("sandbox;")
    assert headers["x-content-type-options"] == "nosniff"


class Trickle:
  """A response that sends one byte at a time and never ends."""

  opened = 0

  def __init__(self, *args, **kwargs):
    Trickle.opened += 1

  def __enter__(self):
    return self

  def __exit__(self, *exc):
    return False

  @property
  def headers(self):
    message = Message()
    message["Content-Type"] = "image/png"
    return message

  def read1(self, n):
    return b"x"

  def geturl(self):
    return "http://127.0.0.1:41000/icon.svg"


def test_one_look_has_one_budget_for_every_request(monkeypatch):
  now = [0.0]

  def clock():
    now[0] += 0.5
    return now[0]

  Trickle.opened = 0
  monkeypatch.setattr(icon.time, "monotonic", clock)
  monkeypatch.setattr(icon._opener, "open", lambda url, timeout: Trickle())
  with pytest.raises(icon.Unreachable):
    icon.search("http://127.0.0.1:41000")
  assert now[0] <= icon.BUDGET + 2
  # The first request used it all; no other started.
  assert Trickle.opened == 1


def test_one_look_at_a_time_per_app(probe, monkeypatch):
  started, release, looks = threading.Event(), threading.Event(), []

  def slow(origin):
    looks.append(origin)
    started.set()
    release.wait(5)
    return ("image/svg+xml", SVG)

  monkeypatch.setattr(icon, "search", slow)
  results = []
  first = threading.Thread(target=lambda: results.append(_icon()))
  first.start()
  assert started.wait(5)
  second = threading.Thread(target=lambda: results.append(_icon()))
  second.start()
  release.set()
  first.join(5)
  second.join(5)
  assert results == [("image/svg+xml", SVG)] * 2
  assert len(looks) == 1


def test_a_failed_write_leaves_no_temp_file(probe, monkeypatch):
  def full(*args):
    raise OSError("disk full")

  monkeypatch.setattr(icon.os, "replace", full)
  with pytest.raises(OSError):
    icon._keep(probe, "image/svg+xml", SVG)
  assert not any(p.name.startswith(".icon") for p in probe.iterdir())


def test_no_proxy_is_asked_instead_of_the_app():
  # The default ProxyHandler, which reads http_proxy and the system's, is left out.
  handlers = icon._opener.handlers
  assert not any(isinstance(h, urllib.request.ProxyHandler) for h in handlers)


def test_an_error_answer_is_an_answer_and_no_connection_is_not(monkeypatch):
  def answers(url, timeout):
    raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)

  def refuses(url, timeout):
    raise urllib.error.URLError(ConnectionRefusedError("refused"))

  monkeypatch.setattr(icon._opener, "open", answers)
  assert icon.search("http://127.0.0.1:41000") is None
  monkeypatch.setattr(icon._opener, "open", refuses)
  with pytest.raises(icon.Unreachable):
    icon.search("http://127.0.0.1:41000")
