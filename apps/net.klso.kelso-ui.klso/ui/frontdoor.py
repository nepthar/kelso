import time
from urllib.parse import quote, urlsplit

import auth
from fastapi.responses import JSONResponse
from web import render, see, wants_html

RATE_LIMITED = "Rate limiter hit - something is hitting this page too often."

GENERAL_HINT = (
  "Every request to this app shares one budget, so a browser left hammering it "
  "holds everyone up. Wait a moment, then reload."
)

RELOAD = "kelso reload kelso-ui"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


# 'self' only: a host may have no internet at all.
def _csp(style_src="'self'"):
  return "; ".join(
    (
      "default-src 'self'",
      "script-src 'self'",
      f"style-src {style_src}",
      "font-src 'self'",
      "img-src 'self' data:",
      "connect-src 'self'",
      "frame-src 'none'",
      "object-src 'none'",
      "base-uri 'none'",
      "form-action 'self'",
      "frame-ancestors 'none'",
    )
  )


CSP = _csp()

# xterm.js styles the terminal through <style> elements it creates.
TERMINAL_CSP = _csp("'self' 'unsafe-inline'")

SECURITY_HEADERS = {
  "Content-Security-Policy": CSP,
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",
  "X-Frame-Options": "DENY",
}


def auth_hint(seconds):
  return (
    f"Ten sign-in attempts an hour, shared by everyone. Another opens in about "
    f"{max(1, round(seconds / 60))} minutes, or clear the count by restarting:"
  )


class Bucket:
  def __init__(self, limit, window):
    self.limit = limit
    self.window = window
    self.count = 0
    self.reset_at = 0.0

  def check(self):
    now = time.monotonic()
    if now - self.reset_at >= self.window:
      self.count = 0
      self.reset_at = now
    self.count += 1
    return self.count <= self.limit

  def retry_after(self):
    return max(1, int(self.reset_at + self.window - time.monotonic()) + 1)


# Per process, not per client: behind a reverse proxy every request comes from
# the proxy. Styles and icons are unmetered: a refused one makes the page look
# broken, and a page asks for an icon per app at once.
general = Bucket(10, 1.0)
signin = Bucket(10, 3600.0)


def _authority(value):
  value = value.strip().lower()
  for default in (":443", ":80"):
    value = value.removesuffix(default)
  return value


def same_origin(headers):
  # SameSite=Lax is not enough: sibling app subdomains are the same site.
  source = headers.get("origin") or headers.get("referer")
  if not source:
    return False
  claimed = _authority(urlsplit(source).netloc)
  if not claimed:
    return False
  names = [headers.get("host") or ""]
  names += (headers.get("x-forwarded-host") or "").split(",")
  return claimed in {_authority(n) for n in names if n.strip()}


def _refuse(request, status, title, message, hint, command="", headers=None):
  headers = {"Cache-Control": "no-store", **(headers or {})}
  if not wants_html(request):
    return JSONResponse({"error": message}, status, headers=headers)
  return render(
    request,
    "notice.html",
    title,
    status_code=status,
    headers=headers,
    message=message,
    hint=hint,
    command=command,
  )


def _limited(request, bucket, hint, command=""):
  retry = {"Retry-After": str(bucket.retry_after())}
  return _refuse(request, 429, "Rate limited", RATE_LIMITED, hint, command, retry)


async def _admit(request, call_next):
  path = request.url.path
  if path.startswith("/static/"):
    return await call_next(request)

  # General first, so a flood spends it before the hour's sign-in guesses.
  unmetered = path.startswith("/icons/") or path == "/stripes.css"
  if not unmetered and not general.check():
    return _limited(request, general, GENERAL_HINT)
  if path == "/login" and request.method == "POST" and not signin.check():
    return _limited(request, signin, auth_hint(signin.retry_after()), RELOAD)

  if request.method not in SAFE_METHODS and not same_origin(request.headers):
    return _refuse(
      request,
      403,
      "Refused",
      "Refused a request from another site.",
      "Something outside this kelso page tried to act on it. If that was you, "
      "open kelso directly and try again from there.",
    )

  if auth.is_open(path) or auth.valid(request.cookies.get(auth.COOKIE)):
    return await call_next(request)
  if not wants_html(request):
    return JSONResponse({"error": "Session expired. Reload and sign in."}, 401)
  # A form post's path may have no GET, so it cannot be `next`.
  if request.method != "GET":
    return see("/login")
  here = path + (f"?{request.url.query}" if request.url.query else "")
  return see(f"/login?next={quote(here)}")


async def front_door(request, call_next):
  response = await _admit(request, call_next)
  for name, value in SECURITY_HEADERS.items():
    response.headers.setdefault(name, value)
  return response


def socket_refusal(ws):
  if not general.check():
    return RATE_LIMITED
  if not same_origin(ws.headers):
    return "Refused a connection from another site."
  if not auth.valid(ws.cookies.get(auth.COOKIE)):
    return "Session expired. Reload and sign in."
  return None
