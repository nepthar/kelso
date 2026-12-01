from urllib.parse import quote

from api import ApiError, api
from fastapi import APIRouter, Request
from web import PageDep, field, see

router = APIRouter()


@router.get("/cron")
def cron(page: PageDep):
  # Furthest first, so time runs down the page to the "now" line; disabled
  # jobs have no time, so they go above all of it.
  jobs = api("/cron")["cron"]
  upcoming = [j for j in jobs if not j["enabled"]]
  upcoming += list(reversed([j for j in jobs if j["enabled"]]))
  runs = api("/activity?verb=cron&limit=25")["activity"]
  return page.render("pages/cron.html", "Cron", upcoming=upcoming, runs=runs)


@router.post("/cron")
async def toggle_cron(request: Request):
  form = await request.form()
  app_id, job = field(form, "app_id"), field(form, "job")
  enabled = bool(field(form, "enabled"))
  try:
    api(
      f"/cron/{quote(app_id, safe='')}/{quote(job, safe='')}",
      "POST",
      {"enabled": enabled},
    )
  except ApiError as e:
    return see("/cron", err=str(e))
  return see("/cron", ok=f"{_word(enabled)} {job} of {app_id}")


@router.get("/cron/kelso")
def builtins(page: PageDep):
  rows = [b | {"every": _every(b)} for b in api("/builtins")["builtins"]]
  return page.render("pages/cron_kelso.html", "Cron", builtins=rows)


@router.post("/cron/kelso")
async def toggle_builtin(request: Request):
  form = await request.form()
  verb, enabled = field(form, "verb"), bool(field(form, "enabled"))
  try:
    api(f"/builtins/{quote(verb, safe='')}", "POST", {"enabled": enabled})
  except ApiError as e:
    return see("/cron/kelso", err=str(e))
  return see("/cron/kelso", ok=f"{_word(enabled)} {verb}")


def _word(enabled):
  return "Enabled" if enabled else "Disabled"


def _every(builtin):
  minutes = builtin.get("minutes")
  if minutes is None:
    return builtin.get("schedule") or ""
  if minutes % 1440 == 0:
    return "daily" if minutes == 1440 else f"every {minutes // 1440} days"
  if minutes % 60 == 0:
    return "hourly" if minutes == 60 else f"every {minutes // 60} hours"
  return f"every {minutes} min"
