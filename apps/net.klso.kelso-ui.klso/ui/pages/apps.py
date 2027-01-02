from urllib.parse import quote

import tomlview
from api import ApiError, api
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from status import in_list
from web import NO_STORE, PageDep, api_json, field, see, submitted_values

router = APIRouter()

PROXIED = ("restrict", "ask", "watch")


@router.get("/")
def home():
  return see("/apps")


# Each key is a `kelso list` filter.
SHOWS = {
  "all": "All",
  "apps": "Apps",
  "services": "Services",
  "running": "Running",
  "stopped": "Stopped",
  "attention": "Needs attention",
}


def _address(routes):
  ordered = sorted(
    routes, key=lambda r: (r.get("name") != "main", bool(r.get("admin")))
  )
  for route in ordered:
    url = route_address(route)
    if url and url.startswith(("https://", "http://")):
      return url
  return None


def _tile(app):
  routes = app.get("routes") or []
  # A stopped app has run units but no containers.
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
  shown = sorted(
    (a for a in apps if in_list(a, show)),
    key=lambda a: (a.get("display_name") or a["app_id"]).lower(),
  )
  tabs = [
    (key, label, sum(1 for a in apps if in_list(a, key)))
    for key, label in SHOWS.items()
  ]
  return page.render(
    "pages/apps.html",
    "Loaded apps",
    apps=[_tile(a) for a in shown],
    total=len(apps),
    tabs=tabs,
    show=show,
    listed_apps=apps,
  )


@router.get("/logs")
def logs_index(page: PageDep):
  apps = api("/apps").get("apps", [])
  return page.render("pages/logs.html", "Logs", apps=apps, listed_apps=apps)


def route_address(route):
  return route.get("published_url") or route.get("host_url")


def _route_links(route):
  providers = (route.get("providers") or []) if route.get("published_url") else []
  links = [(p.get("tag") or "", p["url"]) for p in providers if p.get("url")]
  if route.get("host_url"):
    links.append(("host port", route["host_url"]))
  return links


def port_rows(app):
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


SIGN_IN_PARTS = {
  "web": "signing in with linked accounts via web",
  "client": "API client access",
  "endpoints": "auth endpoints",
}


def sign_in_parts(app):
  """Which parts of sign-in each route declares, read off its access items."""
  parts = {}
  for item in app.get("access") or []:
    match item.get("source") or []:
      case ["sign_in", route]:
        part = "web"
      case ["sign_in", route, "check"]:
        part = "client"
      case ["sign_in", route, "open_paths" | "login_paths"]:
        part = "endpoints"
      case _:
        continue
    parts.setdefault(route, set()).add(part)
  return parts


def sign_in_status(declared):
  """(text, kind, popup) for one route: all parts, some, or none."""
  if not declared:
    return "Sign in not supported", "", ""
  have = [says for part, says in SIGN_IN_PARTS.items() if part in declared]
  lack = [says for part, says in SIGN_IN_PARTS.items() if part not in declared]
  popup = "This route supports:\n" + "\n".join(f"- {says}" for says in have)
  if lack:
    popup += "\nNot defined:\n" + "\n".join(f"- {says}" for says in lack)
  return "Supports sign in", "attention" if lack else "ok", popup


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
  sign_in = sign_in_parts(app)
  return page.render(
    "pages/app.html",
    title,
    back="/apps",
    app=app,
    addresses=[
      (
        r.get("name"),
        route_address(r),
        bool(r.get("admin")),
        sign_in_status(sign_in.get(r.get("name"))),
      )
      for r in app.get("routes") or []
      if route_address(r)
    ],
    access=[i for i in app.get("access") or [] if i.get("category") != "Sign-in"],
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
    body = {"values": submitted_values(form), "unset": form.getlist("unset")}
    api(f"{here}/config-response", "POST", body)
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
  return api_json(f"/apps/{quote(app_id, safe='')}/logs")


@router.get("/apps/{app_id}/diff.json")
def diff_json(app_id: str):
  return api_json(f"/apps/{quote(app_id, safe='')}/diff")


@router.get("/apps/{app_id}/net.json")
def net_json(app_id: str):
  return api_json(f"/apps/{quote(app_id, safe='')}/net")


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
