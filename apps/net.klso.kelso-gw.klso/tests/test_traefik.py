import db
import server
import yaml
from conftest import MEALIE, WIKI, add_app

import apps


def config(tmp_path):
  return yaml.safe_load((tmp_path / "traefik" / "dynamic.yml").read_text())["http"]


def test_first_reload_with_no_apps_writes_sign_in_host(gateway):
  server.reload()
  http = config(gateway)
  assert http["routers"]["gw-auth-0"]["rule"] == "Host(`auth.local`)"


def test_open_app_has_no_middleware(gateway):
  add_app(gateway, "wiki", WIKI)
  http = config(gateway)
  assert http["routers"]["net-klso-wiki-0"] == {
    "entryPoints": ["web"],
    "rule": "Host(`wiki.local`)",
    "service": "net-klso-wiki-0",
  }
  assert http["services"]["net-klso-wiki-0"]["loadBalancer"]["servers"] == [
    {"url": "http://10.0.0.5:41004"}
  ]
  assert "middlewares" not in http
  assert http["routers"]["gw-auth-0"]["rule"] == "Host(`auth.local`)"


def test_gateway_app_gets_forward_auth(gateway):
  add_app(gateway, "mealie", MEALIE)
  db.set_access("net.klso.mealie", "gateway")
  apps.write_traefik(db.all_access())
  http = config(gateway)
  routers = http["routers"]
  assert routers["net-klso-mealie-0"]["middlewares"] == ["net-klso-mealie-auth"]
  assert "net-klso-mealie-1" not in routers
  kelso = routers["net-klso-mealie-0-kelso"]
  assert kelso["rule"] == "Host(`mealie.local`) && PathPrefix(`/.kelso/`)"
  assert kelso["service"] == "gw-main"
  assert "middlewares" not in kelso
  auth = http["middlewares"]["net-klso-mealie-auth"]["forwardAuth"]
  assert auth["address"] == "http://main:8000/forward-auth"
  assert auth["authResponseHeaders"] == [
    "Cookie",
    "X-Forwarded-User",
    "X-Mealie-Reverse-Proxy-Secret",
  ]
  upstream = http["services"]["net-klso-mealie-0"]["loadBalancer"]["servers"]
  assert upstream == [{"url": "http://host.docker.internal:41003"}]
