from functools import cache
from urllib.parse import quote

from api import image
from fastapi import APIRouter
from fastapi.responses import Response
from icons import favicon_svg
from presentation import STATIC
from web import FAVICON, SELF_ID

router = APIRouter()

# Just over the time kelsod gives one look at an app.
TIMEOUT = 7

# What an app sends is served from this origin, so it may not run anything.
HEADERS = {
  "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
  "X-Content-Type-Options": "nosniff",
  "Cache-Control": "private, max-age=60",
}


@cache
def _drawn():
  return (STATIC / "icons" / "app.svg").read_bytes()


@router.get("/icons/{app_id}")
def icon(app_id: str):
  if SELF_ID and app_id == SELF_ID:
    return Response(favicon_svg(*FAVICON), media_type="image/svg+xml", headers=HEADERS)
  found = image(f"/apps/{quote(app_id, safe='')}/icon", timeout=TIMEOUT)
  kind, body = found or ("image/svg+xml", _drawn())
  return Response(body, media_type=kind, headers=HEADERS)
