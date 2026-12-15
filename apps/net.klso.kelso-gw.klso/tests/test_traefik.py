from pathlib import Path

import pytest
import traefik
import yaml
from conftest import add_mealie, add_wiki


def config(gw):
  return yaml.safe_load((gw.config.traefik_dir / "dynamic.yml").read_text())["http"]


def test_every_request_through_443_is_marked_for_the_admin_page(gateway):
  proxy = (Path(traefik.__file__).parent / "proxy.sh").read_text()
  assert "--entrypoints.websecure.http.middlewares=gw-public@file" in proxy
  gateway.write_traefik()
  assert config(gateway)["middlewares"]["gw-public"] == {
    "headers": {"customRequestHeaders": {"X-Kelso-Gw-Public": "1"}}
  }


def test_only_the_admin_entry_point_carries_the_admin_services_key(gateway):
  gateway.write_traefik()
  http = config(gateway)
  key = {"customRequestHeaders": {"X-Kelso-Gw-Admin": gateway.admin_key}}
  assert http["middlewares"]["gw-admin-key"] == {"headers": key}
  with_key = [n for n, r in http["routers"].items() if "gw-admin-key" in str(r)]
  assert with_key == ["gw-admin"] and len(gateway.admin_key) >= 32


def test_startup_with_no_apps_writes_sign_in_host_and_https_redirect(gateway):
  gateway.write_traefik()
  http = config(gateway)
  assert http["routers"]["gw-auth"] == {
    "entryPoints": ["websecure"],
    "rule": "Host(`auth.example.com`)",
    "service": "gw-main",
  }
  assert http["routers"]["gw-https"] == {
    "entryPoints": ["web"],
    "rule": "HostRegexp(`^(.+\\.)?example\\.com$`)",
    "middlewares": ["gw-https"],
    "service": "noop@internal",
  }
  assert http["middlewares"]["gw-https"] == {"redirectScheme": {"scheme": "https"}}


def test_an_open_app_on_the_internet_has_no_auth_middleware(gateway):
  add_wiki(gateway, auth=False)
  gateway.store.set_internet("net.klso.wiki", True, False)
  gateway.write_traefik()
  http = config(gateway)
  assert http["routers"]["net-klso-wiki-0"] == {
    "entryPoints": ["websecure"],
    "rule": "Host(`wiki.example.com`)",
    "service": "net-klso-wiki-0",
  }
  assert http["services"]["net-klso-wiki-0"]["loadBalancer"]["servers"] == [
    {"url": "http://10.0.0.5:41004"}
  ]
  assert "net-klso-wiki-0-auth" not in http["middlewares"]


@pytest.mark.parametrize(
  "sign_in, internet",
  [(None, False), ({"level": None, "login_paths": ["/login"]}, True)],
)
def test_an_open_app_off_the_internet_or_with_logins_asks_and_takes_no_headers(
  gateway, sign_in, internet
):
  gateway.store.put_route(
    "wiki", "net.klso.wiki", "example.com", "10.0.0.5", 41004, "http", sign_in, "kelso"
  )
  gateway.store.set_auth("net.klso.wiki", False)
  gateway.store.set_internet("net.klso.wiki", internet, False)
  gateway.write_traefik()
  http = config(gateway)
  assert http["routers"]["net-klso-wiki-0"]["middlewares"] == ["net-klso-wiki-0-auth"]
  auth = http["middlewares"]["net-klso-wiki-0-auth"]["forwardAuth"]
  assert auth["authResponseHeaders"] == []
  assert auth["trustForwardHeader"] is False
  assert "net-klso-wiki-0-kelso" not in http["routers"]


def test_traefik_trusts_no_forwarded_header_from_a_visitor(gateway):
  # The gateway sorts the LAN from the internet by the address Traefik saw.
  proxy = (Path(traefik.__file__).parent / "proxy.sh").read_text().lower()
  assert "forwardedheaders" not in proxy
  # Some apps read X_Forwarded_User as X-Forwarded-User; a strip middleware
  # removes only the second. Checked on Traefik v3.8.
  assert "--global.aliasheadersstrategy=delete" in proxy
  add_mealie(gateway)
  gateway.write_traefik()
  auth = config(gateway)["middlewares"]["net-klso-mealie-0-auth"]["forwardAuth"]
  assert auth["trustForwardHeader"] is False


def test_gateway_app_gets_forward_auth(gateway):
  add_mealie(gateway)
  gateway.write_traefik()
  http = config(gateway)
  routers = http["routers"]
  assert routers["net-klso-mealie-0"]["middlewares"] == [
    "net-klso-mealie-0-strip",
    "net-klso-mealie-0-auth",
  ]
  kelso = routers["net-klso-mealie-0-kelso"]
  assert kelso["entryPoints"] == ["websecure"]
  assert kelso["rule"] == "Host(`mealie.example.com`) && PathPrefix(`/.kelso/`)"
  assert kelso["service"] == "gw-main"
  assert "middlewares" not in kelso
  auth = http["middlewares"]["net-klso-mealie-0-auth"]["forwardAuth"]
  assert auth["address"] == "http://main:8000/forward-auth"
  assert auth["authResponseHeaders"] == [
    "Cookie",
    "X-Forwarded-User",
    "X-Mealie-Reverse-Proxy-Secret",
  ]
  upstream = http["services"]["net-klso-mealie-0"]["loadBalancer"]["servers"]
  assert upstream == [{"url": "http://host.docker.internal:41003"}]


def test_an_app_never_gets_a_sign_in_header_the_visitor_sent(gateway):
  add_mealie(gateway, auth=False)
  gateway.store.set_internet("net.klso.mealie", True, False)
  gateway.write_traefik()
  http = config(gateway)
  assert http["routers"]["net-klso-mealie-0"]["middlewares"] == [
    "net-klso-mealie-0-strip"
  ]
  assert http["middlewares"]["net-klso-mealie-0-strip"] == {
    "headers": {
      "customRequestHeaders": {
        "X-Forwarded-User": "",
        "X-Mealie-Reverse-Proxy-Secret": "",
      }
    }
  }


def test_paused_app_is_routed_to_the_gateway_itself(gateway):
  add_mealie(gateway)
  gateway.store.set_paused("net.klso.mealie", True)
  gateway.write_traefik()
  http = config(gateway)
  assert http["routers"]["net-klso-mealie-0"] == {
    "entryPoints": ["websecure"],
    "rule": "Host(`mealie.example.com`)",
    "service": "gw-main",
  }
  assert "net-klso-mealie-0" not in http["services"]
  assert "net-klso-mealie-0-auth" not in http["middlewares"]


def test_traefik_is_given_the_admin_certificate(gateway):
  gateway.write_traefik()
  text = (gateway.config.traefik_dir / "dynamic.yml").read_text()
  assert yaml.safe_load(text)["tls"]["stores"]["default"]["defaultCertificate"] == {
    "certFile": "/traefik/admin.crt",
    "keyFile": "/traefik/admin.key",
  }
