import os
from collections import Counter
from typing import Annotated, NamedTuple
from urllib.parse import urlencode

import auth
import settings
import timeline
from api import ApiError, api
from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from icons import favicon
from presentation import environment
from status import sidebar

NO_STORE = {"Cache-Control": "no-store"}

NEEDS_API = 8

# `${klso.kelso_id}`, not this app's id.
INSTANCE_ID = os.environ.get("KELSO_UI_ID", "").strip()
SELF_ID = os.environ.get("KLSO_ID", "").strip()
FAVICON = ("dune", "#f08a4b")


_hostname = ""


def known_hostname():
  return _hostname


def remember_hostname(name):
  global _hostname
  if name:
    _hostname = name


def brand(hostname):
  short = hostname.rsplit(".", 1)[0] if "." in hostname else hostname
  return short or f"Kelso {INSTANCE_ID}".strip()


class NavItem(NamedTuple):
  href: str
  label: str
  icon: str


class NavSection(NamedTuple):
  label: str
  items: tuple[NavItem, ...]


NAV = (
  NavSection(
    "Manage",
    (
      NavItem("/apps", "Apps", "apps"),
      NavItem("/catalog", "Repos", "repos"),
      NavItem("/routes", "Routes", "routes"),
      NavItem("/volumes", "Volumes", "volumes"),
      NavItem("/backups", "Backups", "backups"),
      NavItem("/cron", "Cron", "cron"),
    ),
  ),
  NavSection(
    "Host",
    (
      NavItem("/host", "Overview", "overview"),
      NavItem("/activity", "Activity", "activity"),
      NavItem("/logs", "Logs", "logs"),
      NavItem("/host/shell", "Shell", "shell"),
      NavItem("/host/cleanup", "Cleanup", "cleanup"),
      NavItem("/settings", "Settings", "settings"),
    ),
  ),
)


def nav_active(path):
  rows = [i for section in NAV for i in section.items]
  matches = [i for i in rows if path == i.href or path.startswith(i.href + "/")]
  return max(matches, key=lambda i: len(i.href), default=None)


# (key, label, count) for an All tab and one for each app, as `app_filter` draws.
def app_tabs(app_ids, selected):
  counts = Counter(app_ids)
  tabs = [("", "All", len(app_ids))] + [(a, a, counts[a]) for a in sorted(counts)]
  if selected and selected not in counts:
    tabs.append((selected, selected, 0))
  return tabs


def fmt_size(n):
  if n is None:
    return ""
  size = float(n)
  for unit in ("B", "KB", "MB", "GB", "TB"):
    if size < 1024:
      return f"{size:.1f} {unit}"
    size /= 1024
  return f"{size:.1f} PB"


templates = environment(settings.theme, INSTANCE_ID)
templates.globals.update(
  sidebar=sidebar,
  nav=NAV,
  NEEDS_API=NEEDS_API,
  INSTANCE_ID=INSTANCE_ID,
  is_self=lambda app_id: bool(SELF_ID) and app_id == SELF_ID,
  NO_PASSWORD=auth.TESTING_NO_PASSWORD,
  FAVICON=favicon(*FAVICON),
  lane_columns=timeline.COLUMNS,
  lane_box=timeline.BOX,
)
templates.filters["size"] = fmt_size
templates.filters["brand"] = brand


def render(request, template, title, *, status_code=200, headers=None, **context):
  frame = {
    "title": title,
    "version": "",
    "hostname": known_hostname(),
    "daemon_api": None,
    "here": request.url.path,
    "active": nav_active(request.url.path),
    "back": None,
    "listed_apps": None,
    "layout": "frame.html",
    "ok": request.query_params.get("ok"),
    "err": request.query_params.get("err"),
  }
  html = templates.get_template(template).render(frame | context)
  return HTMLResponse(html, status_code=status_code, headers=headers or NO_STORE)


class Page:
  def __init__(self, request: Request):
    self.request = request
    active = nav_active(request.url.path)
    self.title = active.label if active else "Kelso"
    request.state.page = self

  def render(self, template, title, **context):
    info = api("/version")
    context.setdefault("version", info.get("kelso", ""))
    context.setdefault("daemon_api", info.get("api"))
    remember_hostname(info.get("hostname", ""))
    context.setdefault("hostname", info.get("hostname", ""))
    if self.request.query_params.get("pop") and context.get("poppable"):
      context["layout"] = "solo.html"
    return render(self.request, template, title, **context)


PageDep = Annotated[Page, Depends()]


def wants_html(request):
  return "text/html" in request.headers.get("accept", "")


def api_error(request, exc: ApiError):
  if not wants_html(request):
    return JSONResponse({"error": str(exc)}, status_code=502, headers=NO_STORE)
  page = getattr(request.state, "page", None)
  active = nav_active(request.url.path)
  title = page.title if page else (active.label if active else "Kelso")
  return render(
    request,
    "error.html",
    title,
    status_code=502,
    message=str(exc),
  )


def api_json(path: str) -> JSONResponse:
  try:
    return JSONResponse(api(path), headers=NO_STORE)
  except ApiError as e:
    return JSONResponse({"error": str(e)}, status_code=502, headers=NO_STORE)


def see(location, **params):
  query = urlencode({k: v for k, v in params.items() if v is not None})
  return RedirectResponse(f"{location}?{query}" if query else location, 303)


def field(form, name):
  value = form.get(name)
  return "" if value is None else str(value).strip()


def submitted_values(form):
  return {
    key.removeprefix("set."): field(form, key)
    for key in form
    if key.startswith("set.") and field(form, key)
  }
