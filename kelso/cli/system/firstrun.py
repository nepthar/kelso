import base64
import hashlib
import hmac
import ipaddress
import os
import secrets
import ssl
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from kelso.lib.config import Config
from kelso.lib.configflow import ConfigResponse
from kelso.lib.describe import describe
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import load_run_data
from kelso.operations.config import apply_app_config

WEB_UI = "kelso-ui"
MIN_PASSWORD = 8
MAX_BODY = 4096
WAIT_SECONDS = 5 * 60

BY_HAND = f"""\
To set up the web UI yourself, choose its admin password (typed at a hidden
prompt) and start it; it prints the address to open:
  kelso config {WEB_UI} admin_pass=-
  kelso start {WEB_UI}"""

STYLE = """\
body { background: #F3F2EE; color: #1F2328; font: 14px/1.5 system-ui, sans-serif; padding: 3rem 1rem; }
main { background: #FCFBF8; border: 1px solid #DAD7D0; border-radius: 3px; max-width: 24rem; margin: 0 auto; padding: 0 1rem 1rem; }
h1 { background: #F3F2EE; border-bottom: 1px solid #DAD7D0; border-radius: 2px 2px 0 0; color: #57606A; font-size: 11px; font-weight: 600; letter-spacing: .05em; line-height: 17px; margin: 0 -1rem 1rem; padding: 3px 1rem; text-transform: uppercase; }
label { display: block; margin-top: 1rem; font-weight: 600; }
input { font: inherit; width: 100%; box-sizing: border-box; padding: .35rem .5rem; }
button { font: inherit; margin-top: 1.5rem; padding: .4rem 1.25rem; }
.error { background: #FFF6D6; border: 1px solid #E3CF8A; padding: .5rem .75rem; }
"""

# In the page, not a file of its own: the server is gone by the time a browser
# would ask for one from the last page. The policy allows this block by its hash.
_STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()
CSP = f"default-src 'none'; style-src 'sha256-{_STYLE_HASH}'; form-action 'self'"

SHELL = Template("""\
<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Set up Kelso</title>
<style>$style</style>
<main>
<h1>$title</h1>
$body
</main>
</html>
""")

FORM = Template("""\
$error
<p>Save your recovery phrase in a password manager or other secure area.
You will need it to recover any backups if anything goes wrong with kelso.
The phrase is currently displayed in your terminal. Once you have saved it,
enter two of its words here:</p>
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
<p>This page goes away once you finish.</p>
""")

DONE = """\
<p><b>Kelso is set up and your password has been saved</b>. Go back to your
terminal: kelso starts the web UI there and prints its address. You can close
this page.</p>
"""

REFUSED = """\
<p>Open the address exactly as <code>kelso system init</code> printed it, code
included.</p>
"""


class Setup:
  def __init__(self, words: list[str], save: Callable[[str], None]):
    self.words = words
    self.save = save
    self.code = secrets.token_urlsafe(16)
    self.done = False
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
    try:
      self.save(password)
    except (ValueError, RuntimeError) as e:
      return f"Kelso could not save the password: {e}"
    self.done = True
    return None


def _handler(setup: Setup) -> type[BaseHTTPRequestHandler]:
  class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, format, *args):
      pass

    def _send(self, status: int, title: str, body: str) -> None:
      page = SHELL.substitute(style=STYLE, title=title, body=body).encode()
      self.send_response(status)
      self.send_header("Content-Type", "text/html; charset=utf-8")
      self.send_header("Content-Security-Policy", CSP)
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
    if not isinstance(sys.exc_info()[1], OSError):
      super().handle_error(request, client_address)


def certificate(folder: Path, host: str) -> tuple[Path, Path]:
  try:
    san: x509.GeneralName = x509.IPAddress(ipaddress.ip_address(host))
  except ValueError:
    san = x509.DNSName(host)
  private = ec.generate_private_key(ec.SECP256R1())
  subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Kelso setup")])
  now = datetime.now(UTC)
  built = (
    x509.CertificateBuilder()
    .subject_name(subject)
    .issuer_name(subject)
    .public_key(private.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - timedelta(minutes=5))
    .not_valid_after(now + timedelta(days=2))
    .add_extension(x509.SubjectAlternativeName([san]), critical=False)
    .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    .add_extension(
      x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
    )
    .sign(private, hashes.SHA256())
  )
  cert, key = folder / "cert.pem", folder / "key.pem"
  key.write_bytes(
    private.private_bytes(
      serialization.Encoding.PEM,
      serialization.PrivateFormat.PKCS8,
      serialization.NoEncryption(),
    )
  )
  key.chmod(0o600)
  cert.write_bytes(built.public_bytes(serialization.Encoding.PEM))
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


def ask_in_browser(words: list[str], host: str, save: Callable[[str], None]) -> bool:
  setup = Setup(words, save)
  with tempfile.TemporaryDirectory() as folder:
    httpd = serve(setup, host, Path(folder))
  print(
    f"\nFinish in a browser. Write the phrase above down, then open:\n\n"
    f"    https://{host}:{httpd.server_port}/?code={setup.code}\n\n"
    f"Your browser will warn about the certificate, which this machine just "
    f"made for itself: choose to continue. The page asks for two of those words "
    f"and for the web UI's admin password.\n"
    f"The page closes after {WAIT_SECONDS // 60} minutes. Ctrl-C skips it: kelso "
    f"is set up either way.",
    flush=True,
  )
  deadline = time.monotonic() + WAIT_SECONDS
  try:
    while not setup.done:
      httpd.timeout = deadline - time.monotonic()
      if httpd.timeout <= 0:
        raise RuntimeError(
          f"Setup was not finished in the browser within {WAIT_SECONDS // 60} "
          f"minutes, so its page is closed. Kelso itself is set up; the web UI "
          f"is not. {BY_HAND}"
        )
      httpd.handle_request()
  except KeyboardInterrupt:
    return False
  finally:
    httpd.server_close()
  return True


def run(config: Config, words: list[str], *, human_yes: bool) -> None:
  ctx = KelsoCtx(config)
  app = ctx.resolve_app_id(WEB_UI)

  def save(password: str) -> None:
    response = ConfigResponse(values={"admin_pass": password})
    apply_app_config(ctx.bundle_spec(app), response, ctx)

  if not ask_in_browser(words, config.link_address, save):
    print(f"\nSkipped. {BY_HAND}")
    return
  print("\nSaved the admin password. Next, the web UI:", flush=True)

  from kelso.cli.main import run as run_cli

  os.environ["KELSO_ROOT"] = str(config.kelso_root)
  failed = run_cli(["start", WEB_UI, "--wait", *(["--human-yes"] if human_yes else [])])
  if failed:
    print(f"\nThe web UI was not started. Start it with `kelso start {WEB_UI}`.")
    raise SystemExit(failed)
  ctx = KelsoCtx(config)
  spec = ctx.require_loaded_spec(app)
  route = describe(spec, load_run_data(spec, ctx), ctx).routes[0]
  print(
    f"\nThe web UI is running. Open:\n\n    {route.host_url}\n\n"
    f"Your browser will warn about the certificate, which this machine made "
    f"for itself: choose to continue. Then sign in with the password you chose."
  )
