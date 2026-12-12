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
  back = local_path(field(form, "next")) or "/settings"
  theme = field(form, "theme") or settings.theme()
  if theme not in themes.THEMES:
    return see("/settings", err="Pick a theme from the list.")
  try:
    settings.save({"theme": theme})
  except OSError as e:
    return see("/settings", err=str(e))
  return see(back) if back != "/settings" else see("/settings", ok="Saved")


# Its own stylesheet: the CSP allows no inline style. The address carries the
# colors, so it can be cached.
@router.get("/stripes.css")
def stripes_css():
  return Response(
    stripes.css(INSTANCE_ID),
    media_type="text/css",
    headers={"Cache-Control": "private, max-age=604800, immutable"},
  )
