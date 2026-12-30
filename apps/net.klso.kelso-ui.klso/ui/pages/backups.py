from collections import Counter
from urllib.parse import quote

from api import api
from fastapi import APIRouter
from web import PageDep, api_json

router = APIRouter()


@router.get("/backups")
def backups(page: PageDep, app: str = ""):
  view = api("/backups")
  apps = api("/apps").get("apps", [])
  all_backups = view.get("backups") or []
  counts = Counter(entry["app_id"] for entry in all_backups)
  selected = app.strip()
  tabs = [("", "All", len(all_backups))] + [
    (app_id, app_id, counts[app_id]) for app_id in sorted(counts)
  ]
  if selected and selected not in counts:
    tabs.append((selected, selected, 0))
  shown = (
    [b for b in all_backups if b["app_id"] == selected] if selected else all_backups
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
    tabs=tabs,
    selected_app=selected,
    loaded_apps=loaded_apps,
    listed_apps=apps,
  )


@router.get("/backups/{app_id}/{backup_id}/preview.json")
def restore_preview_json(app_id: str, backup_id: str):
  return api_json(
    f"/backups/{quote(app_id, safe='')}/{quote(backup_id, safe='')}/preview"
  )
