from urllib.parse import quote

import timeline
from api import ApiError, api
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from web import PageDep

router = APIRouter()

LISTED = 100
# What the App column calls a run that belongs to no app.
KELSO = "kelso"


@router.get("/activity")
def activity(page: PageDep, app: str = ""):
  runs = api(f"/activity?limit={timeline.KEPT_RUNS}")["activity"]
  selected = app.strip()
  owners = [run["app_id"] or KELSO for run in runs]
  shown = [
    r
    for r, owner in zip(runs, owners, strict=True)
    if owner == selected or not selected
  ]
  share = timeline.REST if selected == KELSO else selected
  return page.render(
    "pages/activity.html",
    "Activity",
    runs=shown[:LISTED],
    total=len(shown),
    apps=sorted({*owners, selected} - {""}),
    selected_app=selected,
    lane=timeline.week(timeline.runs(runs, {}), share),
  )


@router.get("/activity/{filename}")
def log(filename: str):
  try:
    return api(f"/activity/{quote(filename)}")
  except ApiError as e:
    return JSONResponse({"error": str(e)}, status_code=404)
