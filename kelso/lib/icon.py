"""An app's icon, as the app itself serves it on its own host port.

Kept in the app's run folder as `icon.<ext>`, and looked for again once the
file is old enough. A look that finds nothing leaves `icon.none`. Loading the
app drops both. Only ever fetches from the main route's (or first route's) host
port: never a published domain, and never a redirect or link to anywhere else.
"""

import os
import re
import ssl
import tempfile
import threading
import time
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import (
  HTTPRedirectHandler,
  HTTPSHandler,
  ProxyHandler,
  build_opener,
)

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.route_address import RouteAddressError
from kelso.lib.run_layout import loaded_routes, route_host_port
from kelso.lib.spec import AppSpec

FOUND_FOR = 600
MISSING_FOR = 60
LIMIT = 256 * 1024
TIMEOUT = 1.5
# For every request one look makes: an app that answers slowly cannot hold it.
BUDGET = 5.0
FILES = ("/icon.svg", "/favicon.ico")
# How many <link rel="icon"> a page may send kelsod to.
MAX_LINKS = 4
MISSED = "icon.none"

# What an image file starts with, the type it is served as, and its extension.
MAGIC = (
  (b"\x89PNG\r\n\x1a\n", "image/png"),
  (b"\xff\xd8\xff", "image/jpeg"),
  (b"GIF87a", "image/gif"),
  (b"GIF89a", "image/gif"),
  (b"\x00\x00\x01\x00", "image/x-icon"),
)
EXTENSIONS = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/gif": "gif",
  "image/x-icon": "ico",
  "image/webp": "webp",
  "image/svg+xml": "svg",
}
KINDS = {ext: kind for kind, ext in EXTENSIONS.items()}
_SVG = re.compile(rb"<svg[\s>]", re.IGNORECASE)

# An app's own port is often self-signed, and an icon is untrusted data
# whoever sends it.
_tls = ssl.create_default_context()
_tls.check_hostname = False
_tls.verify_mode = ssl.CERT_NONE


def _same_origin(a: str, b: str) -> bool:
  return urlsplit(a)[:2] == urlsplit(b)[:2]


class _SameOrigin(HTTPRedirectHandler):
  def redirect_request(self, req, fp, code, msg, headers, newurl):
    if not _same_origin(req.full_url, newurl):
      return None
    return super().redirect_request(req, fp, code, msg, headers, newurl)


# No proxy: the environment's or the system's would be asked instead of the app.
_opener = build_opener(ProxyHandler({}), HTTPSHandler(context=_tls), _SameOrigin)
_locks: dict[str, threading.Lock] = {}
_locks_lock = threading.Lock()


def _get(url: str, deadline: float) -> tuple[str, bytes, str] | None:
  """(content type, body, final url), or None for an error, a body over LIMIT, or
  `deadline` (a time.monotonic()) passing."""
  left = deadline - time.monotonic()
  if left <= 0:
    return None
  try:
    with _opener.open(url, timeout=min(TIMEOUT, left)) as response:
      kind = response.headers.get_content_type()
      body = b""
      while len(body) <= LIMIT:
        if time.monotonic() > deadline:
          return None
        chunk = response.read1(LIMIT + 1 - len(body))
        if not chunk:
          break
        body += chunk
      final = response.geturl()
  except (OSError, ValueError, HTTPException):
    return None
  if not body or len(body) > LIMIT:
    return None
  return kind, body, final


def image_kind(body: bytes) -> str | None:
  """The type `body` really is, or None if it is not an image.

  A server's Content-Type is only a claim: one that answers every path with the
  same page still labels /favicon.ico an icon by its extension."""
  for magic, kind in MAGIC:
    if body.startswith(magic):
      return kind
  if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
    return "image/webp"
  head = body[:2048].lstrip(b"\xef\xbb\xbf \t\r\n")
  if head.startswith(b"<") and _SVG.search(head) and b"<html" not in head.lower():
    return "image/svg+xml"
  return None


def _fetch(url: str, deadline: float) -> tuple[str, bytes] | None:
  got = _get(url, deadline)
  if got is None or not got[0].startswith("image/"):
    return None
  kind = image_kind(got[1])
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


def _linked(origin: str, deadline: float) -> tuple[str, bytes] | None:
  got = _get(origin + "/", deadline)
  if got is None or got[0] != "text/html":
    return None
  links = _Links()
  links.feed(got[1].decode("utf-8", "replace"))
  base = urljoin(got[2], links.base or "")
  for href in links.icons[:MAX_LINKS]:
    url = urljoin(base, href)
    if _same_origin(url, origin) and (found := _fetch(url, deadline)):
      return found
  return None


def search(origin: str) -> tuple[str, bytes] | None:
  """The icon the app at `origin` serves, as (type, body), within BUDGET."""
  deadline = time.monotonic() + BUDGET
  for path in FILES:
    if found := _fetch(origin + path, deadline):
      return found
  return _linked(origin, deadline)


def app_origin(spec: AppSpec, ctx: KelsoCtx) -> str | None:
  """scheme://address:port of the app's main route (or first) on this host."""
  if not spec.routes:
    return None
  name = "main" if "main" in spec.routes else next(iter(spec.routes))
  port = route_host_port(spec, name, loaded_routes(spec.app, ctx).get(name))
  if not port:
    return None
  try:
    host = ctx.config.route_address.first() or "127.0.0.1"
  except RouteAddressError:
    return None
  if ":" in host:
    host = f"[{host}]"
  return f"{spec.routes[name].scheme}://{host}:{port}"


def _kept(run_path: Path) -> Path | None:
  return next(
    (p for p in sorted(run_path.glob("icon.*")) if p.suffix[1:] in KINDS), None
  )


def _fresh(path: Path | None, seconds: float) -> bool:
  try:
    return path is not None and time.time() - path.stat().st_mtime < seconds
  except FileNotFoundError:
    return False


def _keep(run_path: Path, kind: str, body: bytes) -> None:
  name = f"icon.{EXTENSIONS[kind]}"
  with tempfile.NamedTemporaryFile(dir=run_path, prefix=".icon.", delete=False) as f:
    try:
      f.write(body)
      f.close()
      os.replace(f.name, run_path / name)
    except BaseException:
      Path(f.name).unlink(missing_ok=True)
      raise
  for path in run_path.glob("icon.*"):
    if path.name != name:
      path.unlink(missing_ok=True)


def _due(run_path: Path) -> bool:
  missed = run_path / MISSED
  if missed.exists():
    return not _fresh(missed, MISSING_FOR)
  return not _fresh(_kept(run_path), FOUND_FOR)


def _read(run_path: Path) -> tuple[str, bytes] | None:
  kept = _kept(run_path)
  try:
    return (KINDS[kept.suffix[1:]], kept.read_bytes()) if kept else None
  except FileNotFoundError:
    return None


def _lock(app: AppID) -> threading.Lock:
  with _locks_lock:
    return _locks.setdefault(app, threading.Lock())


def app_icon(app: AppID, ctx: KelsoCtx) -> tuple[str, bytes] | None:
  """The app's icon as (type, body), from its run folder or the app; None if none.

  One look at a time per app. A look that finds nothing keeps the last icon
  found, and looks again sooner."""
  spec = ctx.loaded_spec(app)
  if spec is None:
    return None
  run_path = ctx.loaded_paths(app).run_path
  if not _due(run_path):
    return _read(run_path)
  with _lock(app):
    if not _due(run_path):
      return _read(run_path)
    origin = app_origin(spec, ctx)
    found = search(origin) if origin else None
    try:
      if found:
        _keep(run_path, *found)
      else:
        (run_path / MISSED).touch()
    except FileNotFoundError:
      # Unloaded while it looked.
      return None
    return found or _read(run_path)


def drop_icon(run_path: Path) -> None:
  for path in run_path.glob("icon.*"):
    path.unlink(missing_ok=True)
