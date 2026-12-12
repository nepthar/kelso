from urllib.parse import quote

from api import ApiError, api
from fastapi import APIRouter, Request
from web import PageDep, field, see, submitted_values

router = APIRouter()


@router.get("/routes")
def routes(page: PageDep):
  body = api("/gateway-providers")
  published, unreachable = [], []
  for p in body["gateway_providers"]:
    try:
      listed = api(f"/gateway-providers/{quote(p['tag'], safe='')}/routes")["routes"]
    except ApiError as e:
      unreachable.append((p["tag"], str(e)))
      continue
    published += [{**r, "provider": p["tag"]} for r in listed]
  return page.render(
    "pages/routes.html",
    "Routes",
    providers=body["gateway_providers"],
    kinds=body["kinds"],
    published=published,
    unreachable=unreachable,
  )


@router.post("/routes")
async def post_routes(request: Request):
  form = await request.form()
  tag, subdomain = field(form, "provider"), field(form, "subdomain")
  try:
    api(
      f"/gateway-providers/{quote(tag, safe='')}/routes/{quote(subdomain, safe='')}",
      "DELETE",
    )
  except ApiError as e:
    return see("/routes", err=str(e))
  return see("/routes", ok=f"Removed route {subdomain} at {tag}")


@router.get("/routes/new")
def new(page: PageDep, tag: str = "", kind: str = ""):
  if tag.strip():
    return see(f"/routes/{quote(tag.strip())}", kind=kind)
  page.title = "New gateway provider"
  kinds = api("/gateway-providers")["kinds"]
  return page.render(
    "pages/route_new.html", "New gateway provider", back="/routes", kinds=kinds
  )


@router.get("/routes/{tag}")
def provider(page: PageDep, tag: str, kind: str = ""):
  page.title = tag
  query = f"?kind={quote(kind)}" if kind else ""
  config = api(f"/gateway-providers/{quote(tag)}/config-request{query}")
  return page.render(
    "pages/gateway_provider.html",
    tag,
    back="/routes",
    config=config,
    tag=tag,
    kind=kind,
  )


@router.post("/routes/{tag}")
async def post_provider(tag: str, request: Request):
  form = await request.form()
  kind = field(form, "kind")
  query = f"?kind={quote(kind)}" if kind else ""
  try:
    api(
      f"/gateway-providers/{quote(tag)}/config-response{query}",
      "POST",
      {"values": submitted_values(form)},
    )
  except ApiError as e:
    return see(f"/routes/{quote(tag)}", kind=kind or None, err=str(e))
  return see("/routes", ok=f"Saved {tag}")
