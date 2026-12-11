from functools import cache
from urllib.parse import quote

from api import fetch
from fastapi import APIRouter
from fastapi.responses import Response
from icons import favicon_svg
from web import FAVICON, SELF_ID, STATIC

router = APIRouter()

# kelsod may ask the app for a few files before it answers.
TIMEOUT = 15

# What an app sends is served from this origin, so it may not run anything.
HEADERS = {
  "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
  "Cache-Control": "private, max-age=60",
}


@cache
def _drawn():
  return (STATIC / "icons" / "app.svg").read_bytes()


@router.get("/icons/{app_id}")
def icon(app_id: str):
  if SELF_ID and app_id == SELF_ID:
    return Response(favicon_svg(*FAVICON), media_type="image/svg+xml", headers=HEADERS)
  found = fetch(f"/apps/{quote(app_id, safe='')}/icon", timeout=TIMEOUT)
  kind, body = found or ("image/svg+xml", _drawn())
  return Response(body, media_type=kind, headers=HEADERS)
