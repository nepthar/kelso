import asyncio
import hashlib
import ipaddress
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
# Set when a browser is sent to sign in; the answer is taken only from the
# browser that holds it.
STATE_COOKIE = "__Host-kelso_gw_state"
STATE_SECONDS = 3600
COOKIE_MAX_AGE = 400 * 86400
CODE_SECONDS = 60
SIGN_IN_SECONDS = 0.05
PASSWORD_LENGTH = 8
LAN_NETWORKS = tuple(
  ipaddress.ip_network(net)
  for net in (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
  )
)
# Traefik passes these on untouched. A tunnel such as Cloudflare's connects
# from the host itself, so only these tell its visitors from the LAN.
FRONT_PROXY_HEADERS = (
  "cf-connecting-ip",
  "cf-ray",
  "cdn-loop",
  "true-client-ip",
  "forwarded",
  "via",
)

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


def ago(t: float) -> str:
  seconds = max(0, time.time() - t)
  for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
    if seconds >= size:
      n = int(seconds // size)
      return f"{n} {unit}{'s' if n > 1 else ''} ago"
  return "just now"


@cache
def asset(name: str) -> str:
  version = hashlib.blake2s((HERE / "static" / name).read_bytes(), digest_size=6)
  return f"/static/{name}?v={version.hexdigest()}"


def client_address(request) -> str:
  forwarded = request.headers.get("x-forwarded-for", "")
  return forwarded.split(",")[-1].strip() or request.client.host


def network_gateways(proc: Path = Path("/proc/net")) -> frozenset | None:
  try:
    v4 = (proc / "route").read_text().splitlines()[1:]
    v6 = (proc / "ipv6_route").read_text().splitlines()
  except OSError:
    return None
  found = {
    ipaddress.IPv4Address(bytes.fromhex(fields[2])[::-1])
    for fields in map(str.split, v4)
    if len(fields) > 2 and fields[1] == "00000000" and int(fields[2], 16)
  }
  if not found:
    return None
  found |= {
    ipaddress.IPv6Address(bytes.fromhex(fields[4]))
    for fields in map(str.split, v6)
    if len(fields) > 4 and int(fields[0], 16) == 0 and fields[1] == "00"
    if int(fields[4], 16)
  }
  return frozenset(found)


def from_lan(request, gateways: frozenset | None) -> bool:
  """`gateways` are the Docker network's own addresses: Docker's userland proxy
  and anything forwarding on the host arrive from them. None when unknown, and
  then nothing is the LAN.
  """
  if gateways is None:
    return False
  h = request.headers
  # Traefik replaces both with the address it saw, so any other value came
  # past it.
  seen = h.getlist("x-forwarded-for")
  if len(seen) != 1 or "," in seen[0]:
    return False
  address = seen[0].strip()
  if h.get("x-real-ip", address) != address:
    return False
  if any(name in h for name in FRONT_PROXY_HEADERS):
    return False
  try:
    ip = ipaddress.ip_address(address)
  except ValueError:
    return False
  ip = getattr(ip, "ipv4_mapped", None) or ip
  if ip.version == 6:
    ip = ipaddress.IPv6Address(int(ip))
  return ip not in gateways and any(ip in net for net in LAN_NETWORKS)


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


async def steadily(checking):
  started = time.monotonic()
  response = await checking
  await asyncio.sleep(max(0, SIGN_IN_SECONDS - (time.monotonic() - started)))
  return response


class Web:
  def __init__(self, instance_id: str = "", *, dev_mode: bool = False, theme=None):
    self.dev_mode = dev_mode
    # Browsers keep a Secure cookie from http://localhost, but not a __Host- one.
    self.visitor_cookie = "kelso_gw" if dev_mode else VISITOR_COOKIE
    self.admin_cookie = "kelso_gw_admin" if dev_mode else ADMIN_COOKIE
    self.host_cookie = HOST_COOKIE
    self.state_cookie = STATE_COOKIE
    self.our_cookies = {self.visitor_cookie, self.host_cookie, self.state_cookie}

    self.stripes_css = stripes.css(instance_id)
    self.theme = lambda: themes.pick(theme() if theme else None)
    # Must match kelso-ui's setup: they share templates.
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
    # Its URL carries the colors, so a browser may cache it.
    return Response(
      self.stripes_css,
      media_type="text/css",
      headers={"Cache-Control": "private, max-age=604800, immutable"},
    )

  def same_origin(self, request, origin: str) -> bool:
    return self.dev_mode or request.headers.get("origin") == origin
