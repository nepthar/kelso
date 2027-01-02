"""kelso-gw and a Bouncer relay in real containers, without kelso: the units as
the bundle's manifest gives them, a visitor at home and one on the internet.
Run it with `./check.sh docker`.
"""

import hashlib
import html
import json
import re
import shlex
import subprocess
import time
import tomllib
from pathlib import Path

import pytest
import requests

from kelso.lib.apps import AppID
from kelso.lib.gateways.base import GatewayProviderError, RouteSpec
from kelso.lib.gateways.kelso_gateway import KelsoGatewayProvider

REPO = Path(__file__).parent.parent
BUNDLE = REPO / "apps/net.klso.kelso-gw.klso"
PYTHON = "ghcr.io/astral-sh/uv:0.9.30-python3.12-bookworm-slim"
CONFIG = {
  "totp_key": "test-totp-key",
  "link_key": "link-key",
  "api_token": "api-token",
  "admin_password": "admin-password",
  "auth_subdomain": "home",
  "sign_in_domain": "",
  "extra_lan_subnets": "",
  "dns_provider": "cloudflare",
  "acme_email": "",
  "acme_ca": "",
  "sign_in_api_address": "",
  "conn.sign_in.socket": "",
  "conn.app.socket": "",
  "klso.kelso_id": "test",
  "klso.source": "https://github.com/nepthar/kelso",
  "klso.commit": "0" * 40,
}
# Kept between runs, for speed: downloads and compiled code.
CACHES = ("venv", "go_cache", "fe_bin")
APP = """
import http.server, json
class App(http.server.BaseHTTPRequestHandler):
  def do_GET(self):
    body = json.dumps({"path": self.path, "headers": dict(self.headers)}).encode()
    self.send_response(200)
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)
http.server.ThreadingHTTPServer(("", 8080), App).serve_forever()
"""
VISIT = """
import http.client, json, socket, ssl, sys
to, port, host, path, sni, headers = sys.argv[1:]
try:
  sock = socket.create_connection((to, int(port)), 5)
  if port != "80":
    tls = ssl._create_unverified_context()
    sock = tls.wrap_socket(sock, server_hostname=sni or host)
  conn = http.client.HTTPConnection(host)
  conn.sock = sock
  conn.request("GET", path, headers=json.loads(headers))
  r = conn.getresponse()
  print(json.dumps([r.status, dict(r.getheaders()), r.read().decode()]))
except OSError:
  print(json.dumps([0, {}, ""]))
"""


def docker(*args, **kwargs) -> str:
  done = subprocess.run(["docker", *args], capture_output=True, text=True, **kwargs)
  assert done.returncode == 0, f"docker {args[0]}: {done.stdout}{done.stderr}"
  return done.stdout.strip()


def eventually(what, check, seconds=30):
  deadline = time.monotonic() + seconds
  while not (found := check()):
    assert time.monotonic() < deadline, f"timed out waiting for {what}"
    time.sleep(0.1)
  return found


def compose_file(cache: str) -> dict:
  manifest = tomllib.loads((BUNDLE / "manifest.toml").read_text())
  volumes = {}

  def mount(name, target):
    volume = manifest["volumes"][name]
    if volume["kind"] == "app":
      return f"{BUNDLE / volume['src']}:{target}:ro"
    kept = {"name": f"{cache}-{name}", "external": True}
    volumes[name] = kept if name in CACHES else {}
    return f"{name}:{target}"

  services = {}
  for name, unit in manifest["run"].items():
    env = {
      key: re.sub(r"\$\{([^}]+)\}", lambda m: CONFIG[m[1]], value)
      for key, value in unit.get("env", {}).items()
    }
    services[name] = {
      "image": unit["image"],
      "command": unit["cmd"],
      "environment": env,
      "volumes": [mount(*v) for v in unit.get("volumes", {}).items()],
      "restart": "no"
      if unit.get("startup_await")
      else unit.get("restart", "unless-stopped"),
      **({"mem_limit": unit["mem_limit"]} if "mem_limit" in unit else {}),
      **unit["compose"],
    }
    if check := unit.get("healthcheck"):
      services[name]["healthcheck"] = {
        "test": ["CMD", *check],
        "interval": "1s",
        "retries": 60,
      }
  # As kelso does: folders belong to the user of the unit that writes them.
  own = [name for name in ("data", "acme", "admin_cert", "venv") if name in volumes]
  services["own"] = {
    "image": services["proxy"]["image"],
    "command": ["chown", "65534:65534", *(f"/v/{name}" for name in own)],
    "volumes": [f"{name}:/v/{name}" for name in own],
  }
  for name in ("main", "proxy"):
    services[name]["depends_on"] = services[name].get("depends_on", {}) | {
      "own": {"condition": "service_completed_successfully"}
    }
  services["proxy"]["environment"]["GW_SELF_SIGNED"] = "1"
  services["proxy"]["ports"] = ["127.0.0.1::8443"]
  services["proxy"]["networks"] = ["default", "internet"]
  services["app"] = {"image": PYTHON, "command": ["python", "-c", APP], "init": True}
  idle = {"image": PYTHON, "command": ["sleep", "infinity"], "init": True}
  services["laptop"] = idle
  services["stranger"] = idle | {"networks": ["internet"]}
  return {
    "services": services,
    "volumes": volumes,
    "networks": {"default": {}, "internet": {}},
  }


class World:
  def __init__(self, tmp_path, request):
    checkout = hashlib.sha256(str(REPO).encode()).hexdigest()[:8]
    self.project = f"kelso-gw-test-{checkout}"
    self.relay = f"{self.project}-relay"
    self.file = tmp_path / "compose.json"
    self.file.write_text(json.dumps(compose_file(self.project)))
    for name in CACHES:
      docker("volume", "create", f"{self.project}-{name}")
    self.down()
    request.addfinalizer(self.down)
    docker("build", "-q", "-t", self.relay, str(BUNDLE / "fe/bouncer"))
    up = ["up", "-d", "--wait", "--wait-timeout", "240", "main", "proxy"]
    try:
      self.compose("up", "--exit-code-from", "build", "build")
      self.compose(*up, "app", "laptop", "stranger")
    except AssertionError as e:
      raise AssertionError(f"{e}\n{self.compose('logs', '--tail', '40')}") from None
    self.admin_url = f"https://{self.compose('port', 'proxy', '8443')}"
    self.kelso = self.provider("example.com")
    self.admin = requests.Session()
    self.admin.verify = False
    self.admin.headers["Origin"] = self.admin_url
    self.post("/admin/sign-in", password=CONFIG["admin_password"])
    # The first domain added is the sign-in domain.
    for domain in ("example.com", "other.org"):
      self.post("/admin/domains", name=domain, token="unused-when-self-signed")

  def provider(self, domain: str) -> KelsoGatewayProvider:
    return KelsoGatewayProvider(
      tag=domain,
      domain=domain,
      app=AppID("net.klso.kelso-gw"),
      loaded=True,
      endpoint=self.admin_url,
      token=CONFIG["api_token"],
      route_address="app",
    )

  def compose(self, *args) -> str:
    return docker("compose", "-p", self.project, "-f", str(self.file), *args)

  def remove_relay(self) -> None:
    # Not docker(): older versions fail when there is none.
    subprocess.run(["docker", "rm", "-f", self.relay], capture_output=True)

  def down(self) -> None:
    self.remove_relay()
    self.compose("down", "-v", "--remove-orphans", "--timeout", "1")

  def post(self, path, **form):
    answer = self.admin.post(self.admin_url + path, data=form)
    assert answer.ok, f"{path}: {answer.status_code} {answer.text}"

  def settings(self) -> str:
    return self.admin.get(f"{self.admin_url}/admin/settings").text

  def visit(self, who, host, path="/", port=443, sni="", headers=None):
    to = self.relay
    if who == "laptop":
      to, port = "proxy", 4443
    args = (
      "python",
      "-c",
      VISIT,
      to,
      str(port),
      host,
      path,
      sni,
      json.dumps(headers or {}),
    )
    return json.loads(self.compose("exec", "-T", who, *args))

  def status(self, *args, **kwargs) -> int:
    return self.visit(*args, **kwargs)[0]

  # The command Settings shows, on a Docker network in place of the machine's own.
  def run_relay(self) -> str:
    found = re.search(r'<pre class="select-all">(.*?)</pre>', self.settings(), re.S)
    run = html.unescape(found[1]).split("&&")[-1].replace("\\\n", " ")
    args = shlex.split(run)[1:]
    for flag, value in (
      ("--name", self.relay),
      ("--network", f"{self.project}_internet"),
      ("--restart", "no"),
    ):
      args[args.index(flag) + 1] = value
    args[args.index("bouncer")] = self.relay
    self.remove_relay()
    docker(*args)
    address = docker(
      "inspect",
      "-f",
      "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
      self.relay,
    )
    self.post("/admin/settings/relay", address=address)
    return next(a for a in args if a.startswith("BOUNCER_KEY=")).split("=")[1]


@pytest.mark.docker
@pytest.mark.filterwarnings("ignore::urllib3.exceptions.InsecureRequestWarning")
def test_a_gateway_and_relay_serve_home_and_the_internet(tmp_path, request):
  w = World(tmp_path, request)
  assert "certificates are self-signed" in w.settings()
  for app in ("open", "gated", "lan"):
    w.kelso.register_route(
      RouteSpec(AppID(f"net.klso.{app}"), 8080, app, "example.com")
    )
  # A second provider, for another domain on the same gateway.
  other = w.provider("other.org")
  assert other.validate() == w.kelso.validate() == []
  with pytest.raises(GatewayProviderError, match="Secondary domains"):
    other.register_route(RouteSpec(AppID("net.klso.lan"), 8080, "lan", "other.org"))
  assert other.published_routes() == []
  assert [r.subdomain for r in w.kelso.published_routes()] == ["gated", "lan", "open"]
  for app, network in (("open", "lan"), ("open", "internet"), ("lan", "lan")):
    grant = {"app": f"net.klso.{app}", "host": f"{app}.example.com", "scope": network}
    answer = w.admin.post(f"{w.admin_url}/api/grants", json=grant | {"level": "pass"})
    assert answer.ok, f"{grant}: {answer.status_code} {answer.text}"
  created = w.admin.post(
    f"{w.admin_url}/admin/domain-accounts",
    data={"username": "alice", "name": "Alice"},
    allow_redirects=False,
  )
  assert created.status_code == 303
  aid = int(created.headers["location"].rsplit("/", 1)[1])
  answer = w.admin.post(
    f"{w.admin_url}/api/grants",
    json={
      "app": "net.klso.gated",
      "host": "gated.example.com",
      "account": aid,
      "scope": "internet",
      "level": "pass",
    },
  )
  assert answer.ok, f"gated: {answer.status_code} {answer.text}"
  w.post("/admin/status/network", network="internet", off=0)

  w.kelso.register_route(
    RouteSpec(AppID("net.klso.open"), 8080, "kiosk-open", "example.com", name="kiosk")
  )
  # At home, before there is a relay.
  assert w.status("laptop", "kiosk-open.example.com") == 403
  assert w.status("laptop", "open.example.com") == 200
  code, _, body = w.visit("laptop", "lan.example.com", "/x%20y?q=1")
  assert code == 200, body
  assert json.loads(body)["path"] == "/x%20y?q=1"
  # Every hostname goes through the same path checks.
  assert w.status("laptop", "gated.example.com", "/x%2Fy") == 400
  assert w.status("laptop", "lan.example.com", "/x%2Fy") == 400
  assert w.status("laptop", "gated.example.com") == 403

  # Use the laptop as an HTTPS source on the Docker bridge.
  assert (
    w.status("laptop", "lan.example.com", headers={"X-Forwarded-For": "192.0.2.1"})
    == 403
  )
  [probe] = w.kelso.recent_requests(limit=1)["requests"]
  peer = probe["peer"]
  assert probe["refusal"] == "untrusted-proxy"
  w.post("/admin/sources", name="edge", peer=peer, address_header="X-Visitor-IP")
  sni = re.search(r"k[0-9a-f]{32}\.example\.com", w.settings())[0]
  source = dict(sni=sni, headers={"X-Visitor-IP": "203.0.113.7"})
  assert w.status("laptop", "lan.example.com") == 403
  assert w.status("laptop", "lan.example.com", **source) == 404
  assert w.status("laptop", "open.example.com", sni=sni) == 0
  w.post("/admin/status/network", network="internet", off=1)
  assert w.status("laptop", "open.example.com", **source) == 404
  w.post("/admin/status/network", network="internet", off=0)
  for restart in (False, True):
    if restart:
      w.compose("restart", "laptop")
    code, _, body = w.visit("laptop", "open.example.com", **source)
    assert code == 200
    headers = json.loads(body)["headers"]
    assert headers["X-Forwarded-For"] == "203.0.113.7"
    assert "X-Visitor-Ip" not in headers
    [entry] = w.kelso.recent_requests(limit=1)["requests"]
    assert (entry["peer"], entry["client"], entry["source"]) == (
      peer,
      "203.0.113.7",
      "edge",
    )
  w.post("/admin/sources/delete", name="edge")
  assert w.status("laptop", "lan.example.com", **source) == 403
  assert w.status("laptop", "lan.example.com") == 200

  first = w.run_relay()
  w.post("/admin/domains/example.com/relay", enabled="true")

  def reachable():
    return w.status("stranger", "open.example.com") == 200

  eventually("the relay", reachable)
  assert w.status("stranger", "kiosk-open.example.com") == 0
  code, _, body = w.visit("stranger", "open.example.com")
  # A private address from the relay never reaches an app, which might trust it.
  assert json.loads(body)["headers"]["X-Forwarded-For"] == "192.0.0.8"
  assert w.status("stranger", "gated.example.com") == 401
  assert w.status("stranger", "lan.example.com") == 0
  code, headers, _ = w.visit("stranger", "open.example.com", "/a", port=80)
  assert code in (301, 302, 308)
  assert headers["Location"] == "https://open.example.com/a"

  # Rules: on a path at home, on an address at the relay, for strangers only.
  w.kelso.add_rule({"path": "/secret", "path_is": "prefix"}, "", "1h")
  assert w.status("stranger", "open.example.com", "/%73ecret/x") == 403
  assert w.status("laptop", "open.example.com", "/secret/x") == 200
  with pytest.raises(GatewayProviderError, match="more than one path"):
    w.kelso.add_rule({"path": "/%2573ecret"}, "", "1h")
  network = json.loads(docker("network", "inspect", f"{w.project}_internet"))
  subnet = network[0]["IPAM"]["Config"][0]["Subnet"]
  blocked = w.kelso.add_rule({"addresses": [subnet]}, "", "1h")
  eventually("the relay to drop them", lambda: not reachable())
  w.kelso.end_rule(blocked["id"])
  eventually("the ended rule", reachable)

  # A new key shuts the old relay out until it runs the new command.
  w.post("/admin/settings/relay-key")
  eventually("the old key's refusal", lambda: "refused the key" in w.settings())
  assert not reachable()
  second = w.run_relay()
  assert second != first
  eventually("the relay with the new key", reachable)

  # Both units restart, as in an update: routes and rules are kept.
  w.compose("restart", "--timeout", "10", "main", "proxy")
  eventually("the relay after a restart", reachable)
  assert w.status("stranger", "open.example.com", "/secret") == 403
  assert w.status("laptop", "lan.example.com") == 200

  logs = w.compose("logs") + docker("logs", w.relay)
  assert first not in logs and second not in logs
