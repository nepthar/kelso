import settings
import stripes
import themes
import tomlview
from api import api
from fastapi import APIRouter, Request
from fastapi.responses import Response
from paths import local_path
from web import INSTANCE_ID, PageDep, field, see

router = APIRouter()


@router.get("/settings")
def settings_page(page: PageDep):
  problem = None
  try:
    settings.load()
  except RuntimeError as e:
    problem = str(e)
  text = api("/config").get("text") or ""
  doc, error = tomlview.parse(text)
  return page.render(
    "pages/settings.html",
    "Settings",
    themes=themes.THEMES,
    theme=settings.theme(),
    text=text,
    doc=doc,
    error=error,
    **({"err": problem} if problem else {}),
  )


@router.post("/settings")
async def post_settings(request: Request):
  form = await request.form()
  # The sidebar's theme button posts from any page, and goes back to it.
  back = local_path(field(form, "next")) or "/settings"
  theme = field(form, "theme") or settings.theme()
  if theme not in themes.THEMES:
    return see("/settings", err="Pick a theme from the list.")
  try:
    settings.save({"theme": theme})
  except OSError as e:
    return see("/settings", err=str(e))
  return see(back) if back != "/settings" else see("/settings", ok="Saved")


# The racing stripes' colors. A stylesheet of its own because the
# Content-Security-Policy allows no inline style; its address carries the colors,
# so it can be kept.
@router.get("/stripes.css")
def stripes_css():
  one, two, three = stripes.colors(INSTANCE_ID)
  return Response(
    f":root {{ --stripe-1: {one}; --stripe-2: {two}; --stripe-3: {three}; }}\n",
    media_type="text/css",
    headers={"Cache-Control": "private, max-age=604800, immutable"},
  )
