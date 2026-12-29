import asyncio
from urllib.parse import quote, urlencode

from api import STARTED_BY, ApiError, api, open_socket
from fastapi import APIRouter, WebSocket
from frontdoor import TERMINAL_CSP, socket_refusal
from web import PageDep, brand
from websockets.exceptions import ConnectionClosed, InvalidHandshake

router = APIRouter()

REFUSED = 4003
# Reserved codes a close frame may not carry.
UNSENDABLE = {1005, 1006, 1015}


@router.get("/apps/{app_id}/shell")
def shell_page(page: PageDep, app_id: str, unit: str = ""):
  page.title = app_id
  app = api(f"/apps/{quote(app_id)}")
  running = [u["name"] for u in app.get("units", []) if u.get("state") == "running"]
  if unit not in running:
    unit = running[0] if running else ""
  title = f"Shell on {app.get('display_name') or app_id}"
  if unit:
    title += f" / {unit}"
  here = f"/apps/{quote(app_id)}/shell"
  return _render(
    page,
    title,
    back=f"/apps/{quote(app_id)}",
    app_id=app_id,
    src=f"{here}/ws?{urlencode({'unit': unit})}" if unit else "",
    pop=f"{here}?{urlencode({'unit': unit, 'pop': 1})}",
    commands=[c for c in app.get("commands", []) if c.get("unit") == unit],
  )


def _render(page, title, **context):
  response = page.render("pages/shell.html", title, poppable=True, **context)
  response.headers["Content-Security-Policy"] = TERMINAL_CSP
  return response


@router.websocket("/apps/{app_id}/shell/ws")
async def shell_socket(ws: WebSocket, app_id: str, unit: str = "main"):
  query = urlencode({"unit": unit, "started_by": STARTED_BY})
  await _bridge(ws, f"/apps/{quote(app_id)}/shell?{query}")


@router.get("/host/shell")
def host_shell_page(page: PageDep):
  page.title = "Shell"
  version = api("/version")
  return _render(
    page,
    f"Shell on {brand(version.get('hostname') or '')}",
    app_id="",
    src="/host/shell/ws",
    pop="/host/shell?pop=1",
    commands=[],
  )


@router.websocket("/host/shell/ws")
async def host_shell_socket(ws: WebSocket):
  await _bridge(ws, f"/host/shell?{urlencode({'started_by': STARTED_BY})}")


async def _bridge(ws, path):
  refusal = socket_refusal(ws)
  await ws.accept()
  if refusal:
    await ws.close(REFUSED, refusal)
    return
  try:
    async with open_socket(path) as upstream:
      code, reason = await _relay(ws, upstream)
  except (OSError, InvalidHandshake, ApiError) as e:
    code, reason = 1011, f"Cannot reach kelsod: {e}"
  if code is not None:
    code = 1011 if code in UNSENDABLE else code
    # A close reason is capped at 123 bytes.
    await ws.close(code, reason.encode()[:120].decode(errors="ignore"))


async def _relay(ws, upstream):
  async def up():
    while True:
      message = await ws.receive()
      if message["type"] == "websocket.disconnect":
        return
      await upstream.send(message.get("bytes") or message.get("text") or "")

  async def down():
    try:
      async for message in upstream:
        match message:
          case bytes():
            await ws.send_bytes(message)
          case _:
            await ws.send_text(message)
    except ConnectionClosed:
      pass

  browser, kelsod = asyncio.create_task(up()), asyncio.create_task(down())
  done, pending = await asyncio.wait(
    {browser, kelsod}, return_when=asyncio.FIRST_COMPLETED
  )
  for task in pending:
    task.cancel()
  await asyncio.gather(browser, kelsod, return_exceptions=True)
  if kelsod in done:
    return upstream.close_code or 1011, upstream.close_reason or ""
  return None, ""
