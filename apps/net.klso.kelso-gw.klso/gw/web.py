"""Shared HTTP helpers, cookies, templates, and formatting for visitor and admin apps."""

import asyncio
import hashlib
import time
from functools import cache
from pathlib import Path

import icons
import stripes
import themes
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, StrictUndefined

import apps

HERE = Path(__file__).parent
VISITOR_COOKIE = "__Host-kelso_gw"
HOST_COOKIE = "__Host-kelso_gw_host"
ADMIN_COOKIE = "__Host-kelso_gw_admin"
# On an app's host from the moment the gateway sends a browser to sign in: the
# sign-in's answer is taken only from the browser that holds it.
STATE_COOKIE = "__Host-kelso_gw_state"
STATE_SECONDS = 3600
COOKIE_MAX_AGE = 400 * 86400
CODE_SECONDS = 60
SIGN_IN_SECONDS = 0.05
PASSWORD_LENGTH = 8

# No page is framed, kept by the browser, or runs anything this gateway did not serve.
PAGE_HEADERS = {
  "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
  "X-Frame-Options": "DENY",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",
  "Cache-Control": "no-store",
}

BROWSERS = [
  ("Edg/", "Edge"),
  ("OPR/", "Opera"),
  ("Firefox/", "Firefox"),
  ("Chrome/", "Chrome"),
  ("Safari/", "Safari"),
  ("curl/", "curl"),
]
SYSTEMS = [
  ("iPhone", "iPhone"),
  ("iPad", "iPad"),
  ("Android", "Android"),
  ("Mac OS X", "macOS"),
  ("Windows", "Windows"),
  ("CrOS", "ChromeOS"),
  ("Linux", "Linux"),
]


def browser(agent: str) -> str:
  """A short name for a user agent, such as "Firefox on macOS"."""
  name = next((n for key, n in BROWSERS if key in agent), "Unknown browser")
  system = next((n for key, n in SYSTEMS if key in agent), "")
  return f"{name} on {system}" if system else name


def ago(t: float) -> str:
  seconds = max(0, time.time() - t)
  for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
    if seconds >= size:
      n = int(seconds // size)
      return f"{n} {unit}{'s' if n > 1 else ''} ago"
  return "just now"


@cache
def asset(name: str) -> str:
  """A static file's URL, named by its contents so a browser never keeps an old one."""
  version = hashlib.blake2s((HERE / "static" / name).read_bytes(), digest_size=6)
  return f"/static/{name}?v={version.hexdigest()}"


def client_address(request) -> str:
  forwarded = request.headers.get("x-forwarded-for", "")
  return forwarded.split(",")[-1].strip() or request.client.host


def set_cookie(response, name: str, token: str, max_age: int = COOKIE_MAX_AGE) -> None:
  response.set_cookie(
    name, token, max_age=max_age, secure=True, httponly=True, samesite="lax"
  )


def parse_cookies(
  raw: str, host_cookie: str, strip_names: set[str]
) -> tuple[str | None, str]:
  """Extracts `host_cookie` and returns the Cookie header without `strip_names`, in one pass."""
  if not raw:
    return None, ""
  token = None
  kept: list[str] = []
  for part in raw.split(";"):
    part = part.strip()
    if not part:
      continue
    name, sep, value = part.partition("=")
    name = name.strip()
    if sep and name == host_cookie and token is None:
      token = value.strip()
    if name not in strip_names:
      kept.append(part)
  return token, "; ".join(kept)


async def steadily(checking):
  """Every sign-in answer takes at least this long, so how long one took says little."""
  started = time.monotonic()
  response = await checking
  await asyncio.sleep(max(0, SIGN_IN_SECONDS - (time.monotonic() - started)))
  return response


class Web:
  """Template rendering, stripe CSS, and cookie/origin settings for one Gateway."""

  def __init__(self, instance_id: str = "", *, dev_mode: bool = False, theme=None):
    """`theme` returns the chosen theme's id, or anything else for none chosen."""
    self.dev_mode = dev_mode
    # A browser keeps a Secure cookie from http://localhost, but not a __Host- one.
    self.visitor_cookie = "kelso_gw" if dev_mode else VISITOR_COOKIE
    self.admin_cookie = "kelso_gw_admin" if dev_mode else ADMIN_COOKIE
    self.host_cookie = HOST_COOKIE
    self.state_cookie = STATE_COOKIE
    self.our_cookies = {self.visitor_cookie, self.host_cookie, self.state_cookie}

    self.stripes_css = stripes.css(instance_id)
    self.theme = lambda: themes.pick(theme() if theme else None)
    # As kelso-ui sets its own up, so a template they share reads the same in both.
    self.templates = Jinja2Templates(
      env=Environment(
        loader=FileSystemLoader(HERE / "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
      )
    )
    self.templates.env.filters["when"] = lambda t: time.strftime(
      "%Y-%m-%d %H:%M %Z", time.localtime(t)
    )
    self.templates.env.filters["browser"] = browser
    self.templates.env.filters["ago"] = ago
    self.templates.env.globals.update(
      asset=asset,
      theme_name=self.theme,
      theme_url=lambda: asset(f"themes/{self.theme()}.css"),
      stripes_url=f"/stripes.css?v={stripes.version(instance_id)}",
      app_name=apps.app_name,
      line_icon=icons.line_icon,
      mdi=icons.mdi,
      glyph=icons.glyph,
    )

  def page(self, request, name: str, status: int = 200, **context):
    return self.templates.TemplateResponse(
      request, name, context, status_code=status, headers=PAGE_HEADERS
    )

  def message(self, request, text: str, status: int):
    return self.page(request, "message.html", status, text=text)

  def stripes_response(self) -> Response:
    # Its address carries the colors, so a browser can keep it.
    return Response(
      self.stripes_css,
      media_type="text/css",
      headers={"Cache-Control": "private, max-age=604800, immutable"},
    )

  def same_origin(self, request, origin: str) -> bool:
    return self.dev_mode or request.headers.get("origin") == origin
