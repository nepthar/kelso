import hmac
import ipaddress
import os
import secrets
import ssl
import subprocess
import tempfile
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlsplit

from kelso.lib.config import Config
from kelso.lib.configflow import ConfigResponse
from kelso.lib.configflow.app import apply_app_config
from kelso.lib.describe import describe
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import load_run_data

WEB_UI = "kelso-ui"
MIN_PASSWORD = 8
MAX_BODY = 4096

BY_HAND = f"""\
To set up the web UI yourself, choose its admin password (typed at a hidden
prompt) and start it; it prints the address to open:
  kelso config {WEB_UI} admin_pass=-
  kelso start {WEB_UI}"""

# kelso-ui's light color tokens. pyproject.toml copies the file in from
# shared-ui/ when kelso is built; a checkout reads it where it is.
_BUILT_THEME = Path(__file__).parent / "firstrun_theme.css"
_SOURCE_THEME = Path(__file__).parents[2] / "shared-ui/files/static/themes/light.css"


def _theme() -> str:
  return (_BUILT_THEME if _BUILT_THEME.is_file() else _SOURCE_THEME).read_text()


SHELL = Template("""\
<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Set up Kelso</title>
<style>
$theme
  body { background: var(--ground); color: var(--ink); font: 14px/1.5 system-ui, sans-serif; margin: 0; padding: 3rem 1rem; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 3px; max-width: 24rem; margin: 0 auto; }
  h1 { background: var(--strip); border-bottom: 1px solid var(--line); font-size: 1em; margin: 0; padding: .5rem 1rem; }
  .body { padding: .25rem 1rem 1rem; }
  label { display: block; margin-top: 1rem; font-weight: 600; }
  input { background: var(--panel); border: 1px solid var(--line-strong); border-radius: 3px; color: inherit; font: inherit; width: 100%; box-sizing: border-box; padding: .35rem .5rem; }
  button { background: var(--primary-wash); border: 1px solid var(--link); border-radius: 3px; color: var(--link); font: inherit; font-weight: 600; margin-top: 1.5rem; padding: .4rem 1.25rem; }
  .error { background: var(--notice); border: 1px solid var(--notice-line); border-radius: 3px; padding: .5rem .75rem; }
  .muted { color: var(--ink-3); }
</style>
<section class="card"><h1>$title</h1><div class="body">
$body
</div></section>
</html>
""")

#

FORM = Template("""\
$error
<p>Save your recovery phrase in a password manage or other secure area.
you will need it to recover any backups if anything goes wrong with kelso.
The phrase is currently displayed in your terminal. Once you save them,
enter two of them here:</p>
<form method="post" action="/">
  <input type="hidden" name="code" value="$code">
  <label for="a">Word $a</label>
  <input id="a" name="word_a" autocomplete="off" autocapitalize="none" spellcheck="false" required autofocus>
  <label for="b">Word $b</label>
  <input id="b" name="word_b" autocomplete="off" autocapitalize="none" spellcheck="false" required>
  <label for="pw">Admin password for the web UI</label>
  <input id="pw" type="password" name="password" autocomplete="new-password" minlength="$min" required>
  <label for="pw2">The same password again</label>
  <input id="pw2" type="password" name="again" autocomplete="new-password" minlength="$min" required>
  <button type="submit">Finish</button>
</form>
<p class="muted">This page goes away once you finish.</p>
""")

DONE = """\
<p><b>Kelso is set up and your password has been saved</b>. Kelso is starting the web UI, which takes about a minute the
first time, and will print its address to your termainl. You can close this page.</p>
"""

REFUSED = """\
<p>Open the address exactly as <code>kelso init</code> printed it, code
included.</p>
"""


class Setup:
  """What the page knows, and the password once it has been given."""

  def __init__(self, words: list[str]):
    self.words = words
    self.code = secrets.token_urlsafe(16)
    self.password: str | None = None
    self.ask = self._pick()

  def _pick(self) -> list[int]:
    return sorted(secrets.SystemRandom().sample(range(len(self.words)), 2))

  def allows(self, code: str) -> bool:
    return hmac.compare_digest(code.encode(), self.code.encode())

  def form(self, error: str = "") -> str:
    a, b = self.ask
    return FORM.substitute(
      error=f'<p class="error">{escape(error)}</p>' if error else "",
      code=escape(self.code),
      a=a + 1,
      b=b + 1,
      min=MIN_PASSWORD,
    )

  def submit(self, fields: dict[str, str]) -> str | None:
    """Take the form; the error to show with it again, or None once it is done."""
    a, b = self.ask
    given = [fields.get(name, "").strip().lower() for name in ("word_a", "word_b")]
    if given != [self.words[a], self.words[b]]:
      self.ask = self._pick()
      return (
        f"Those are not words {a + 1} and {b + 1} of the phrase in your "
        f"terminal. Try these two."
      )
    password = fields.get("password", "")
    if len(password) < MIN_PASSWORD:
      return f"The password needs at least {MIN_PASSWORD} characters."
    if password != fields.get("again", ""):
      return "The two passwords are not the same."
    self.password = password
    return None


def _handler(setup: Setup) -> type[BaseHTTPRequestHandler]:
  class Handler(BaseHTTPRequestHandler):
    # One request at a time: a connection that says nothing must not hold the
    # page from the person it is for.
    timeout = 10

    def log_message(self, format, *args):
      pass

    def _send(self, status: int, title: str, body: str) -> None:
      page = SHELL.substitute(title=title, body=body, theme=_theme()).encode()
      self.send_response(status)
      self.send_header("Content-Type", "text/html; charset=utf-8")
      self.send_header("Content-Length", str(len(page)))
      self.send_header("Cache-Control", "no-store")
      self.send_header("Referrer-Policy", "no-referrer")
      self.end_headers()
      self.wfile.write(page)

    def _refuse(self) -> None:
      self._send(403, "Not this address", REFUSED)

    def do_GET(self):
      url = urlsplit(self.path)
      code = parse_qs(url.query).get("code", [""])[0]
      if url.path != "/" or not setup.allows(code):
        return self._refuse()
      self._send(200, "Set up Kelso", setup.form())

    def do_POST(self):
      try:
        length = int(self.headers.get("Content-Length", ""))
      except ValueError:
        return self._refuse()
      if not 0 < length <= MAX_BODY:
        return self._refuse()
      parsed = parse_qs(self.rfile.read(length).decode(errors="replace"))
      fields = {name: values[0] for name, values in parsed.items()}
      if not setup.allows(fields.get("code", "")):
        return self._refuse()
      error = setup.submit(fields)
      if error is not None:
        return self._send(200, "Set up Kelso", setup.form(error))
      self._send(200, "THESE WORDS ARE ACCEPTED", DONE)

  return Handler


class _Server(HTTPServer):
  def handle_error(self, request, client_address):
    # A browser hangs up on a certificate it has not been told to accept yet.
    pass


def certificate(folder: Path, host: str) -> tuple[Path, Path]:
  """Make a throwaway certificate for host in folder; its cert and key files."""
  try:
    ipaddress.ip_address(host)
    name = f"IP:{host}"
  except ValueError:
    name = f"DNS:{host}"
  cert, key = folder / "cert.pem", folder / "key.pem"
  command = ["openssl", "req", "-x509", "-newkey", "ec", "-nodes", "-days", "2"]
  command += ["-pkeyopt", "ec_paramgen_curve:prime256v1"]
  command += ["-subj", "/CN=Kelso setup", "-addext", f"subjectAltName={name}"]
  command += ["-keyout", str(key), "-out", str(cert)]
  result = subprocess.run(command, capture_output=True, text=True)
  if result.returncode:
    raise RuntimeError(f"openssl could not make a certificate: {result.stderr}")
  return cert, key


def serve(setup: Setup, host: str, folder: Path) -> HTTPServer:
  httpd = _Server(("0.0.0.0", 0), _handler(setup))
  tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
  tls.load_cert_chain(*certificate(folder, host))
  # The handshake waits for the handler, whose timeout then covers it: on
  # accept, a connection that says nothing would hold the page from everyone.
  httpd.socket = tls.wrap_socket(
    httpd.socket, server_side=True, do_handshake_on_connect=False
  )
  return httpd


def ask_in_browser(words: list[str], host: str) -> str | None:
  """Serve the page until it is finished; the password, or None on Ctrl-C."""
  setup = Setup(words)
  with tempfile.TemporaryDirectory() as folder:
    httpd = serve(setup, host, Path(folder))
  print(
    f"\nFinish in a browser. Write the phrase above down, then open:\n\n"
    f"    https://{host}:{httpd.server_port}/?code={setup.code}\n\n"
    f"Your browser will warn about the certificate, which this machine just "
    f"made for itself: choose to continue. The page asks for two of those words "
    f"and for the web UI's admin password, then kelso starts the web UI.\n"
    f"Ctrl-C skips this: kelso is set up either way.",
    flush=True,
  )
  try:
    while setup.password is None:
      httpd.handle_request()
  except KeyboardInterrupt:
    return None
  finally:
    httpd.server_close()
  return setup.password


def run(config: Config, words: list[str]) -> None:
  password = ask_in_browser(words, config.link_address)
  if password is None:
    print(f"\nSkipped. {BY_HAND}")
    return

  ctx = KelsoCtx(config)
  app = ctx.resolve_app_id(WEB_UI)
  with ctx.locked(f"config {app}", app):
    response = ConfigResponse(values={"admin_pass": password})
    apply_app_config(ctx.bundle_spec(app), response, ctx)
  print("\nSaved the admin password. Starting the web UI:", flush=True)

  from kelso.cli.main import run as run_cli

  # The person who asked for the web UI here is who --accept-danger answers to.
  os.environ["KELSO_ROOT"] = str(config.kelso_root)
  failed = run_cli(["start", WEB_UI, "--wait", "--accept-danger"])
  if failed:
    raise SystemExit(failed)
  ctx = KelsoCtx(config)
  spec = ctx.require_loaded_spec(app)
  route = describe(spec, load_run_data(spec, ctx), ctx).routes[0]
  print(
    f"\nThe web UI is running. Open:\n\n    {route.host_url}\n\n"
    f"Your browser will warn about the certificate, which this machine made "
    f"for itself: choose to continue. Then sign in with the password you chose."
  )
