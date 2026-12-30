from urllib.parse import quote

from api import ApiError, api
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from web import NO_STORE, PageDep

router = APIRouter()


@router.get("/backups")
def backups(page: PageDep, app: str = ""):
  view = api("/backups")
  apps = api("/apps").get("apps", [])
  all_backups = view.get("backups") or []
  counts: dict[str, int] = {}
  for entry in all_backups:
    app_id = entry["app_id"]
    counts[app_id] = counts.get(app_id, 0) + 1
  selected = app.strip()
  tabs = [("", "All", len(all_backups))] + [
    (app_id, app_id, counts[app_id]) for app_id in sorted(counts)
  ]
  if selected and selected not in counts:
    tabs.append((selected, selected, 0))
  shown = (
    [b for b in all_backups if b["app_id"] == selected] if selected else all_backups
  )
  loaded_apps = {a["app_id"]: a for a in apps}
  back = f"/apps/{quote(selected)}" if selected and selected in loaded_apps else None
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
  try:
    return JSONResponse(
      api(f"/backups/{quote(app_id)}/{quote(backup_id)}/preview"),
      headers=NO_STORE,
    )
  except ApiError as e:
    return JSONResponse({"error": str(e)}, status_code=502, headers=NO_STORE)
