import re
import ssl
import time
from functools import cache
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, build_opener

from api import API, ApiError, api
from fastapi import APIRouter
from fastapi.responses import Response
from icons import favicon_svg
from web import FAVICON, SELF_ID, STATIC

router = APIRouter()

FOUND_FOR = 600
MISSING_FOR = 60
LIMIT = 256 * 1024
TIMEOUT = 1.5
FILES = ("/icon.svg", "/favicon.ico")
LOOPBACK = ("localhost", "127.0.0.1", "::1")

# Icon fetches alone skip certificate checks: an app's own port is often
# self-signed, and an icon is untrusted data whoever sends it.
_tls = ssl.create_default_context()
_tls.check_hostname = False
_tls.verify_mode = ssl.CERT_NONE

# What an app sends is served from this origin, so it may not run anything.
HEADERS = {
  "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
  "Cache-Control": "private, max-age=60",
}

_kept = {}


class _SameOrigin(HTTPRedirectHandler):
  def redirect_request(self, req, fp, code, msg, headers, newurl):
    here, there = urlsplit(req.full_url), urlsplit(newurl)
    if (here.scheme, here.netloc) != (there.scheme, there.netloc):
      return None
    return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = build_opener(HTTPSHandler(context=_tls), _SameOrigin)


@cache
def _drawn(name):
  return (STATIC / "icons" / f"{name}.svg").read_bytes()


def _get(url):
  try:
    with _opener.open(url, timeout=TIMEOUT) as response:
      kind = response.headers.get_content_type()
      body = response.read(LIMIT + 1)
      final = response.geturl()
  except (OSError, ValueError, HTTPException):
    return None
  if not body or len(body) > LIMIT:
    return None
  return kind, body, final


# What an image file starts with, and the type it is served as.
MAGIC = (
  (b"\x89PNG\r\n\x1a\n", "image/png"),
  (b"\xff\xd8\xff", "image/jpeg"),
  (b"GIF87a", "image/gif"),
  (b"GIF89a", "image/gif"),
  (b"\x00\x00\x01\x00", "image/x-icon"),
)
_SVG = re.compile(rb"<svg[\s>]", re.IGNORECASE)


def _image_kind(body):
  """The type `body` really is, or None if it is not an image. A server's
  Content-Type is only a claim: one that answers every path with the same page
  still labels /favicon.ico an icon by its extension."""
  for magic, kind in MAGIC:
    if body.startswith(magic):
      return kind
  if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
    return "image/webp"
  head = body[:2048].lstrip(b"\xef\xbb\xbf \t\r\n")
  if head.startswith(b"<") and _SVG.search(head) and b"<html" not in head.lower():
    return "image/svg+xml"
  return None


def _fetch(url):
  got = _get(url)
  if got is None or not got[0].startswith("image/"):
    return None
  kind = _image_kind(got[1])
  return (kind, got[1]) if kind else None


class _Links(HTMLParser):
  def __init__(self):
    super().__init__()
    self.base = None
    self.icons = []

  def handle_starttag(self, tag, attrs):
    attrs = dict(attrs)
    href = attrs.get("href")
    if not href:
      return
    if tag == "base" and self.base is None:
      self.base = href
    elif tag == "link" and "icon" in (attrs.get("rel") or "").lower().split():
      self.icons.append(href)


def _linked(origin):
  got = _get(origin + "/")
  if got is None or got[0] != "text/html":
    return None
  links = _Links()
  links.feed(got[1].decode("utf-8", "replace"))
  base = urljoin(got[2], links.base or "")
  for href in links.icons:
    url = urljoin(base, href)
    if _origin(url) == origin and (found := _fetch(url)):
      return found
  return None


def _origin(url, loopback=""):
  try:
    parts = urlsplit(url or "")
    port = f":{parts.port}" if parts.port else ""
  except ValueError:
    return None
  if parts.scheme not in ("http", "https") or not parts.hostname:
    return None
  host = loopback if loopback and parts.hostname in LOOPBACK else parts.hostname
  return f"{parts.scheme}://{host}{port}"


def _origins(route):
  kelsod = API.split("://", 1)[-1].rsplit(":", 1)[0] if API else ""
  found = []
  for origin in (
    _origin(route.get("published_url")),
    _origin(route.get("host_url"), kelsod),
  ):
    if origin and origin not in found:
      found.append(origin)
  return found


def _search(route):
  for origin in _origins(route):
    for path in FILES:
      if found := _fetch(origin + path):
        return found
    if found := _linked(origin):
      return found
  return None


def _choose(routes, route):
  if route:
    return next((r for r in routes if r["name"] == route), None)
  return next((r for r in routes if r["name"] == "main"), routes[0] if routes else None)


@router.get("/icons/{app_id}")
@router.get("/icons/{app_id}/{route}")
def icon(app_id: str, route: str = ""):
  drawn = "route" if route else "app"
  if SELF_ID and app_id == SELF_ID:
    return Response(favicon_svg(*FAVICON), media_type="image/svg+xml", headers=HEADERS)
  hit = _kept.get((app_id, route))
  if hit and hit[0] > time.monotonic():
    found = hit[1]
  else:
    try:
      routes = api(f"/apps/{quote(app_id, safe='')}").get("routes", [])
    except ApiError:
      routes = None
    chosen = _choose(routes or [], route)
    if chosen is None:
      found = None
    else:
      found = _search(chosen)
      ttl = FOUND_FOR if found else MISSING_FOR
      # An icon is only ever replaced by another one: a look that finds
      # nothing (the app is stopped, or briefly answering with an error) keeps
      # the last one found, and looks again sooner.
      found = found or (hit[1] if hit else None)
      _kept[(app_id, route)] = (time.monotonic() + ttl, found)
  kind, body = found or ("image/svg+xml", _drawn(drawn))
  return Response(body, media_type=kind, headers=HEADERS)
