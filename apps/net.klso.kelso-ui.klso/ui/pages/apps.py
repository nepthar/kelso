from urllib.parse import quote

import tomlview
from api import ApiError, api
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from status import needs_attention
from web import NO_STORE, PageDep, field, see, submitted_values

router = APIRouter()

PROXIED = ("restrict", "ask", "watch")
# The run_groups listed under Services (`kelso ps @svcs`).
SERVICE_RUN_GROUPS = ("always", "service", "network")


@router.get("/")
def home():
  return see("/apps")


def _running(app):
  return bool((app.get("containers") or {}).get("running"))


# The Loaded apps page's filters: ?show=<key>, its tab label, and who it keeps.
SHOWS = {
  "all": ("All", lambda app: True),
  "running": ("Running", _running),
  "stopped": ("Stopped", lambda app: not _running(app)),
  "attention": ("Needs attention", needs_attention),
}


def _address(routes):
  """The main route's address, as Info picks it (`route_address`). Falls
  through to the next route with a web address."""
  ordered = sorted(
    routes, key=lambda r: (r.get("name") != "main", bool(r.get("admin")))
  )
  for route in ordered:
    url = route_address(route)
    if url and url.startswith(("https://", "http://")):
      return url
  return None


def _tile(app):
  """An /apps entry, shaped for its card."""
  routes = app.get("routes") or []
  # A stopped app has no containers to count, but still has its run units.
  counts = app.get("run_units") or app.get("containers") or {}
  return {
    **app,
    "units": (counts.get("running") or 0, counts.get("total") or 0),
    "description": app.get("description") or "",
    "issues": len(app.get("issues") or []),
    "address": _address(routes),
    "routes": len(routes),
  }


@router.get("/apps")
def apps_list(page: PageDep, show: str = "all"):
  apps = api("/apps").get("apps", [])
  show = show if show in SHOWS else "all"
  keep = SHOWS[show][1]
  shown = sorted(
    (a for a in apps if keep(a)),
    key=lambda a: (a.get("display_name") or a["app_id"]).lower(),
  )
  tiles = [_tile(a) for a in shown if a.get("run_group") not in SERVICE_RUN_GROUPS]
  services = [_tile(a) for a in shown if a.get("run_group") in SERVICE_RUN_GROUPS]
  tabs = [
    (key, label, sum(1 for a in apps if test(a)))
    for key, (label, test) in SHOWS.items()
  ]
  return page.render(
    "pages/apps.html",
    "Loaded apps",
    apps=tiles,
    services=services,
    # Folded while every service is up, so a stopped one is never hidden.
    services_open=show != "all" or not all(_running(a) for a in services),
    total=len(apps),
    tabs=tabs,
    show=show,
  )


@router.get("/logs")
def logs_index(page: PageDep):
  apps = [a for a in api("/apps").get("apps", []) if a.get("state") == "loaded"]
  return page.render("pages/logs.html", "Logs", apps=apps)


def route_address(route):
  """A route's one address (visual-direction.md, "Single app"): its default
  provider's URL, then the next provider's, then the host port."""
  urls = [p.get("url") for p in route.get("providers") or []]
  return next((u for u in [*urls, route.get("host_url")] if u), None)


def _route_links(route):
  providers = route.get("providers") or []
  links = [(p.get("tag") or "", p["url"]) for p in providers if p.get("url")]
  if route.get("host_url"):
    links.append(("host port", route["host_url"]))
  return links


def port_rows(app):
  """Every port the app publishes, web routes first, with each address that
  reaches it as (label, url)."""
  rows = []
  for r in app.get("routes") or []:
    links = _route_links(r)
    if not links:
      continue
    proto = r.get("scheme") or links[0][1].split("://", 1)[0]
    rows.append(
      {
        "where": f"{r.get('unit')}:{r.get('container_port')}",
        "proto": proto,
        "name": r.get("name"),
        "desc": r.get("desc") or "",
        "admin": bool(r.get("admin")),
        "links": links,
      }
    )
  for p in app.get("ports") or []:
    if p.get("host_port") is None:
      continue
    rows.append(
      {
        "where": f"{p.get('unit')}:{p.get('container_port')}",
        "proto": p.get("proto") or "tcp",
        "name": p.get("name"),
        "desc": p.get("desc") or "",
        "admin": False,
        "links": [],
      }
    )
  return rows


def volume_rows(app):
  """The app's volumes, each with where its run units mount it. A volume only
  a unit names still gets a row. With one run unit a mount is its path; with
  several, `unit:path`."""
  units = app.get("units") or []
  rows = {v["name"]: {**v, "mounts": [], "desc": ""} for v in app.get("volumes") or []}
  for unit in units:
    for v in unit.get("volumes") or []:
      row = rows.setdefault(
        v["name"],
        {**v, "path": None, "bytes": None, "bind": None, "mounts": [], "desc": ""},
      )
      where = v.get("path") or ""
      row["mounts"].append(where if len(units) == 1 else f"{unit['name']}:{where}")
      row["desc"] = row["desc"] or v.get("desc") or ""
  return list(rows.values())


def running_units(app):
  return [u["name"] for u in app.get("units") or [] if u.get("state") == "running"]


@router.get("/apps/{app_id}")
def detail(page: PageDep, app_id: str):
  page.title = app_id
  app = api(f"/apps/{quote(app_id)}")
  config = api(f"/apps/{quote(app_id)}/config-request")
  mode = next(
    (f.get("value") for f in config.get("fields", []) if f["name"] == "network.mode"),
    None,
  )
  net, net_error = None, None
  if mode in PROXIED:
    try:
      net = api(f"/apps/{quote(app_id)}/net")
    except ApiError as e:
      net_error = str(e)
  title = app.get("display_name") or app_id
  return page.render(
    "pages/app.html",
    title,
    back="/apps",
    app=app,
    addresses=[
      (r.get("name"), route_address(r), bool(r.get("admin")))
      for r in app.get("routes") or []
      if route_address(r)
    ],
    ports=port_rows(app),
    volumes=volume_rows(app),
    running=running_units(app),
    config=config,
    mode=mode,
    net=net,
    net_error=net_error,
  )


@router.get("/apps/{app_id}/manifest")
def manifest(page: PageDep, app_id: str):
  page.title = app_id
  app = api(f"/apps/{quote(app_id)}")
  title = f"{app.get('display_name') or app_id} manifest"
  path = f"$kelso/var/run/{app_id}/app_bundle/manifest.toml"
  doc, error = tomlview.parse(app.get("manifest_text"), app.get("access") or ())
  return page.render(
    "pages/app_manifest.html",
    title,
    back=f"/apps/{quote(app_id)}",
    text=app.get("manifest_text") or "",
    doc=doc,
    error=error,
    path=path,
  )


@router.post("/apps/{app_id}")
async def post_config(app_id: str, request: Request):
  form = await request.form()
  here = f"/apps/{quote(app_id)}"
  if field(form, "action") != "config":
    return see(here)
  try:
    api(f"{here}/config-response", "POST", {"values": submitted_values(form)})
  except ApiError as e:
    return see(here, err=str(e))
  return see(here, ok="Saved")


@router.get("/apps/{app_id}/logs")
def logs(page: PageDep, app_id: str):
  page.title = app_id
  app = api(f"/apps/{quote(app_id)}")
  tail = api(f"/apps/{quote(app_id)}/logs")
  title = f"Logs · {app.get('display_name') or app_id}"
  return page.render(
    "pages/app_logs.html",
    title,
    back=f"/apps/{quote(app_id)}",
    app_id=app_id,
    logs=tail,
  )


@router.get("/apps/{app_id}/logs.json")
def logs_json(app_id: str):
  try:
    return JSONResponse(api(f"/apps/{quote(app_id)}/logs"), headers=NO_STORE)
  except ApiError as e:
    return JSONResponse({"error": str(e)}, status_code=502, headers=NO_STORE)


@router.get("/apps/{app_id}/net.json")
def net_json(app_id: str):
  try:
    return JSONResponse(api(f"/apps/{quote(app_id)}/net"), headers=NO_STORE)
  except ApiError as e:
    return JSONResponse({"error": str(e)}, status_code=502, headers=NO_STORE)


@router.post("/apps/{app_id}/net.json")
async def net_decide(app_id: str, request: Request):
  try:
    body = await request.json()
  except ValueError:
    body = None
  decisions = body.get("decisions") if isinstance(body, dict) else None
  if not isinstance(decisions, dict):
    return JSONResponse({"error": "Expected decisions"}, status_code=400)
  try:
    view = api(f"/apps/{quote(app_id)}/net", "POST", {"decisions": decisions})
  except ApiError as e:
    return JSONResponse({"error": str(e)}, status_code=400, headers=NO_STORE)
  return JSONResponse(view, headers=NO_STORE)
