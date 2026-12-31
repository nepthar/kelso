from urllib.parse import quote

import timeline
from api import api
from fastapi import APIRouter
from web import PageDep, api_json, fmt_size

router = APIRouter()


@router.get("/backups")
def backups(page: PageDep, app: str = ""):
  view = api("/backups")
  apps = api("/apps").get("apps", [])
  all_backups = view.get("backups") or []
  selected = app.strip()
  shown = (
    [b for b in all_backups if b["app_id"] == selected] if selected else all_backups
  )
  marks = sorted(
    (
      {
        "t": timeline.at(b["taken_at"]),
        "share": b["app_id"],
        "name": b["app_id"],
        "what": b["reason"],
        "status": fmt_size(b["size"]),
        "routine": False,
        "failed": False,
      }
      for b in all_backups
    ),
    key=lambda mark: mark["t"],
  )
  loaded_apps = {a["app_id"] for a in apps}
  back = (
    f"/apps/{quote(selected, safe='')}"
    if selected and selected in loaded_apps
    else None
  )
  return page.render(
    "pages/backups.html",
    "Backups",
    back=back,
    view={**view, "backups": shown},
    apps=sorted({*(b["app_id"] for b in all_backups), selected} - {""})
    if all_backups
    else [],
    lane=timeline.week(marks, selected),
    selected_app=selected,
    loaded_apps=loaded_apps,
    listed_apps=apps,
  )


@router.get("/backups/{app_id}/{backup_id}/preview.json")
def restore_preview_json(app_id: str, backup_id: str):
  return api_json(
    f"/backups/{quote(app_id, safe='')}/{quote(backup_id, safe='')}/preview"
  )
