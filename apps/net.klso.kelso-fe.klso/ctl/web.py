"""Templates, page headers and small formatting shared by the controller's pages."""

import hashlib
from functools import cache
from pathlib import Path

import icons
import stripes
import themes
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, StrictUndefined

HERE = Path(__file__).parent

# No page is framed, kept by the browser, or runs anything this controller did not serve.
PAGE_HEADERS = {
  "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
  "X-Frame-Options": "DENY",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",
  "Cache-Control": "no-store",
}

# The first key found in a User-Agent names it. Order matters: Edge says Chrome too.
BROWSERS = [
  ("Edg/", "Edge"),
  ("OPR/", "Opera"),
  ("Firefox/", "Firefox"),
  ("Chrome/", "Chrome"),
  ("Safari/", "Safari"),
  ("curl/", "curl"),
  ("Wget/", "Wget"),
  ("python-requests", "python-requests"),
  ("python-httpx", "httpx"),
  ("Go-http-client", "Go"),
  ("bot", "bot"),
]


def browser(agent: str) -> str:
  """A short name for a User-Agent: Firefox, curl, python-requests."""
  found = next((n for key, n in BROWSERS if key in agent), "")
  return found or agent.split("/")[0][:20]


def size(n: int) -> str:
  for unit, at in (("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
    if n >= at:
      return f"{n / at:.1f} {unit}"
  return f"{n} B"


@cache
def asset(name: str) -> str:
  """A static file's URL, named by its contents so a browser never keeps an old one."""
  version = hashlib.blake2s((HERE / "static" / name).read_bytes(), digest_size=6)
  return f"/static/{name}?v={version.hexdigest()}"


def client_address(request) -> str:
  forwarded = request.headers.get("x-forwarded-for", "")
  return forwarded.split(",")[-1].strip() or request.client.host


class Web:
  """Template rendering and the stripes for one controller."""

  def __init__(self, instance_id: str = "", *, theme):
    """`theme` returns the chosen theme's id, or anything else for none chosen."""
    self.stripes_css = stripes.css(instance_id)
    self.theme = lambda: themes.pick(theme())
    self.templates = Jinja2Templates(
      env=Environment(
        loader=FileSystemLoader(HERE / "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
      )
    )
    self.templates.env.filters["browser"] = browser
    self.templates.env.globals.update(
      asset=asset,
      theme_name=self.theme,
      theme_url=lambda: asset(f"themes/{self.theme()}.css"),
      stripes_url=f"/stripes.css?v={stripes.version(instance_id)}",
      line_icon=icons.line_icon,
      mdi=icons.mdi,
      glyph=icons.glyph,
    )

  def page(self, request, name: str, status: int = 200, **context):
    return self.templates.TemplateResponse(
      request, name, context, status_code=status, headers=PAGE_HEADERS
    )

  def stripes_response(self) -> Response:
    # Its address carries the colors, so a browser can keep it.
    return Response(
      self.stripes_css,
      media_type="text/css",
      headers={"Cache-Control": "private, max-age=604800, immutable"},
    )
