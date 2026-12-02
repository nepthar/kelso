import tomlview
from api import api
from fastapi import APIRouter
from web import PageDep, render

router = APIRouter()


def _bundles():
  body = api("/catalog")
  contested = body.get("contested", {})
  catalogs = body.get("catalogs", [])
  for entry in catalogs:
    for bundle in entry.get("apps") or []:
      bundle["repo"] = entry.get("name") or bundle.get("repo") or ""
      bundle["others"] = [
        r
        for r in contested.get(bundle.get("app_id") or "") or []
        if r != bundle["repo"]
      ]
  return catalogs


@router.get("/catalog")
def catalog(page: PageDep):
  repos = {r.get("name"): r for r in api("/repos").get("repos", [])}
  return page.render("pages/catalog.html", "Repos", catalogs=_bundles(), repos=repos)


@router.get("/catalog/{repo}/{app_id}")
def bundle(page: PageDep, repo: str, app_id: str):
  page.title = app_id
  found = next(
    (
      b
      for c in _bundles()
      if c.get("name") == repo
      for b in c.get("apps") or []
      if b.get("app_id") == app_id
    ),
    None,
  )
  if found is None:
    return render(page.request, "not_found.html", "Not found", status_code=404)
  doc, error = tomlview.parse(
    found.get("manifest") or found.get("text"), found.get("access") or ()
  )
  return page.render(
    "pages/catalog_app.html",
    found.get("display_name") or app_id,
    back="/catalog",
    app=found,
    doc=doc,
    error=error,
  )
