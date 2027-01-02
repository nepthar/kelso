import asyncio
import time

import frontend
import stripes
import themes
import throttle
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates
from presentation import environment

import apps

VISITOR_COOKIE = "__Host-kelso_gw"
HOST_COOKIE = "__Host-kelso_gw_host"
ADMIN_COOKIE = "__Host-kelso_gw_admin"
# Set when a browser is sent to sign in; the answer is taken only from the
# browser that holds it.
STATE_COOKIE = "__Host-kelso_gw_state"
# Only a hint to check Home. No session or account data travels to sibling hosts.
HOME_HINT = "__Secure-kelso_home"
STATE_SECONDS = 3600
COOKIE_MAX_AGE = 400 * 86400
CODE_SECONDS = 60
SIGN_IN_SECONDS = 0.05
PASSWORD_LENGTH = 8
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
  name = next((n for key, n in BROWSERS if key in agent), "Unknown browser")
  system = next((n for key, n in SYSTEMS if key in agent), "")
  return f"{name} on {system}" if system else name


def _span(seconds: float) -> str:
  for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
    if seconds >= size:
      n = int(seconds // size)
      return f"{n} {unit}{'s' if n > 1 else ''}"
  return ""


def ago(t: float) -> str:
  span = _span(time.time() - t)
  return f"{span} ago" if span else "just now"


def time_left(t: float) -> str:
  return f"in {_span(t - time.time()) or 'under a minute'}"


def client_address(request) -> str:
  if visitor := request.headers.get(frontend.VISITOR_HEADER):
    return visitor
  forwarded = request.headers.get("x-forwarded-for", "")
  return forwarded.split(",")[-1].strip() or request.client.host


def from_lan(request) -> bool:
  return request.headers.get(frontend.ORIGIN_HEADER) == "lan"


# The internet's addresses are apart from the LAN's: a relay or source
# reports any address it likes, the LAN's own included.
def throttle_key(request) -> str:
  place = "lan" if from_lan(request) else "internet"
  return f"{place} {throttle.address_key(client_address(request))}"


def set_cookie(response, name: str, token: str, max_age: int = COOKIE_MAX_AGE) -> None:
  response.set_cookie(
    name, token, max_age=max_age, secure=True, httponly=True, samesite="lax"
  )


def parse_cookies(
  raw: str, host_cookie: str, strip_names: set[str]
) -> tuple[str | None, str]:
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


# Waits until SIGN_IN_SECONDS after a password check started, so that how long it
# took says nothing about the account.
async def steady(started: float) -> None:
  await asyncio.sleep(max(0, SIGN_IN_SECONDS - (time.monotonic() - started)))


async def steadily(checking):
  started = time.monotonic()
  response = await checking
  await steady(started)
  return response


class Web:
  def __init__(
    self,
    instance_id: str = "",
    *,
    dev_mode: bool = False,
    theme=None,
    assets_under: str = "",
  ):
    self.dev_mode = dev_mode
    # Browsers keep a Secure cookie from http://localhost, but not a __Host- one.
    self.visitor_cookie = "kelso_gw" if dev_mode else VISITOR_COOKIE
    self.admin_cookie = "kelso_gw_admin" if dev_mode else ADMIN_COOKIE
    self.host_cookie = HOST_COOKIE
    self.state_cookie = STATE_COOKIE
    self.our_cookies = {
      self.visitor_cookie,
      self.host_cookie,
      self.state_cookie,
      HOME_HINT,
      self.admin_cookie,
    }

    self.stripes_css = stripes.css(instance_id)
    self.theme = lambda: themes.pick(theme() if theme else None)
    self.templates = Jinja2Templates(
      env=environment(self.theme, instance_id, assets_under)
    )
    self.templates.env.filters["when"] = lambda t: time.strftime(
      "%Y-%m-%d %H:%M %Z", time.localtime(t)
    )
    self.templates.env.filters["browser"] = browser
    self.templates.env.filters["ago"] = ago
    self.templates.env.filters["time_left"] = time_left
    self.templates.env.globals["app_name"] = apps.app_name

  def page(self, request, name: str, status: int = 200, **context):
    return self.templates.TemplateResponse(
      request, name, context, status_code=status, headers=PAGE_HEADERS
    )

  def message(self, request, text: str, status: int):
    return self.page(request, "message.html", status, text=text)

  def stripes_response(self) -> Response:
    # Its URL carries the colors, so a browser may cache it.
    return Response(
      self.stripes_css,
      media_type="text/css",
      headers={"Cache-Control": "private, max-age=604800, immutable"},
    )

  def same_origin(self, request, origin: str) -> bool:
    return self.dev_mode or request.headers.get("origin") == origin
