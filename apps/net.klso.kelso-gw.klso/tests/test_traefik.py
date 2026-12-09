import yaml
from conftest import add_mealie, add_wiki


def config(gw):
  return yaml.safe_load((gw.config.traefik_dir / "dynamic.yml").read_text())["http"]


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


def test_open_app_has_no_auth_middleware(gateway):
  add_wiki(gateway)
  http = config(gateway)
  assert http["routers"]["net-klso-wiki-0"] == {
    "entryPoints": ["websecure"],
    "rule": "Host(`wiki.example.com`)",
    "service": "net-klso-wiki-0",
  }
  assert http["services"]["net-klso-wiki-0"]["loadBalancer"]["servers"] == [
    {"url": "http://10.0.0.5:41004"}
  ]
  assert "net-klso-wiki-auth" not in http["middlewares"]


def test_gateway_app_gets_forward_auth(gateway):
  add_mealie(gateway)
  gateway.store.set_auth("net.klso.mealie", True)
  gateway.write_traefik()
  http = config(gateway)
  routers = http["routers"]
  assert routers["net-klso-mealie-0"]["middlewares"] == [
    "net-klso-mealie-strip",
    "net-klso-mealie-auth",
  ]
  kelso = routers["net-klso-mealie-0-kelso"]
  assert kelso["entryPoints"] == ["websecure"]
  assert kelso["rule"] == "Host(`mealie.example.com`) && PathPrefix(`/.kelso/`)"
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


def test_an_app_never_gets_a_sign_in_header_the_visitor_sent(gateway):
  add_mealie(gateway)
  http = config(gateway)
  assert http["routers"]["net-klso-mealie-0"]["middlewares"] == [
    "net-klso-mealie-strip"
  ]
  assert http["middlewares"]["net-klso-mealie-strip"] == {
    "headers": {
      "customRequestHeaders": {
        "X-Forwarded-User": "",
        "X-Mealie-Reverse-Proxy-Secret": "",
      }
    }
  }


def test_paused_app_is_routed_to_the_gateway_itself(gateway):
  add_mealie(gateway)
  gateway.store.set_auth("net.klso.mealie", True)
  gateway.store.set_paused("net.klso.mealie", True)
  gateway.write_traefik()
  http = config(gateway)
  assert http["routers"]["net-klso-mealie-0"] == {
    "entryPoints": ["websecure"],
    "rule": "Host(`mealie.example.com`)",
    "service": "gw-main",
  }
  assert "net-klso-mealie-0" not in http["services"]
  assert "net-klso-mealie-auth" not in http["middlewares"]


def test_the_admin_certificate_is_made_once_and_named_to_traefik(gateway, tmp_path):
  import tls

  tls.ensure(tmp_path / "tls", "example.com")
  made = (tmp_path / "tls" / "cert.pem").read_bytes()
  tls.ensure(tmp_path / "tls", "example.com")
  assert (tmp_path / "tls" / "cert.pem").read_bytes() == made
  assert (tmp_path / "tls" / "key.pem").stat().st_mode & 0o777 == 0o600

  gateway.write_traefik()
  text = (gateway.config.traefik_dir / "dynamic.yml").read_text()
  assert yaml.safe_load(text)["tls"]["stores"]["default"]["defaultCertificate"] == {
    "certFile": "/tls/cert.pem",
    "keyFile": "/tls/key.pem",
  }
