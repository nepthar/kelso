from urllib.parse import parse_qs, urlsplit

import db
import pytest
import yaml
from conftest import MEALIE, add_app

import apps

AUTH = "https://auth.example.com"
HOST = "mealie.example.com"


@pytest.fixture
def domain(gateway, monkeypatch):
  monkeypatch.setattr(apps, "DOMAIN", "example.com")
  add_app(gateway, "mealie", MEALIE)
  db.set_access("net.klso.mealie", "gateway")
  db.add_passcode("net.klso.mealie", "kitchen", "123456", "family")
  apps.write_traefik(db.all_access())
  return gateway


def forward_auth(client, cookie=""):
  headers = {
    "x-forwarded-host": HOST,
    "x-forwarded-uri": "/recipes",
    "x-forwarded-proto": "https",
    "x-forwarded-for": "10.0.0.9",
    "accept": "text/html",
  }
  if cookie:
    headers["cookie"] = cookie
  return client.get("http://main:8000/forward-auth", headers=headers)


def test_a_domain_route_is_served_on_websecure_and_http_is_redirected(domain):
  text = (domain / "traefik" / "dynamic.yml").read_text()
  http = yaml.safe_load(text)["http"]
  routers = http["routers"]

  [name] = [n for n, r in routers.items() if r["rule"] == f"Host(`{HOST}`)"]
  assert routers[name]["entryPoints"] == ["websecure"]
  assert routers[f"{name}-kelso"]["entryPoints"] == ["websecure"]
  assert routers["gw-auth-1"] == {
    "entryPoints": ["websecure"],
    "rule": "Host(`auth.example.com`)",
    "service": "gw-main",
  }
  assert routers["gw-https"]["entryPoints"] == ["web"]
  assert routers["gw-https"]["rule"] == "HostRegexp(`^(.+\\.)?example\\.com$`)"
  assert http["middlewares"]["gw-https"] == {"redirectScheme": {"scheme": "https"}}


def test_without_a_domain_its_routes_are_not_served(gateway):
  add_app(gateway, "mealie", MEALIE)
  routers = yaml.safe_load((gateway / "traefik" / "dynamic.yml").read_text())["http"][
    "routers"
  ]

  assert all("example.com" not in r["rule"] for r in routers.values())
  assert "gw-https" not in routers


def test_the_domain_signs_in_on_its_own_host_with_secure_cookies(domain, visitor):
  start = forward_auth(visitor)
  location = start.headers["location"]
  assert location.startswith(f"{AUTH}/sign-in?")
  assert "isn't encrypted" not in visitor.get(location).text

  query = parse_qs(urlsplit(location).query)
  data = {"app": query["app"][0], "return": query["return"][0], "passcode": "123456"}
  sent = visitor.post(f"{AUTH}/sign-in", data=data, headers={"origin": AUTH})
  assert sent.status_code == 303
  [session] = sent.headers.get_list("set-cookie")
  assert session.startswith("__Host-kelso_gw=") and "Secure" in session
  assert sent.headers["location"].startswith(f"https://{HOST}/.kelso/callback?")

  callback = visitor.get(sent.headers["location"], headers={"cookie": "old=1"})
  assert callback.headers["location"] == f"https://{HOST}/recipes"
  assert callback.headers["clear-site-data"] == '"storage"'
  cookies = callback.headers.get_list("set-cookie")
  [host_cookie] = [c for c in cookies if c.startswith("__Host-kelso_gw_host=")]
  assert "Secure" in host_cookie and "Path=/" in host_cookie
  assert "Max-Age=" in host_cookie
  assert "Domain" not in host_cookie

  token = host_cookie.split("=", 1)[1].split(";")[0]
  allowed = forward_auth(visitor, f"__Host-kelso_gw_host={token}; a=1")
  assert allowed.status_code == 200
  assert allowed.headers["cookie"] == "a=1"
  assert allowed.headers["x-forwarded-user"] == "family"
  assert forward_auth(visitor, f"kelso_gw_host={token}").status_code == 302


def test_a_local_origin_cannot_post_to_the_domains_sign_in_host(domain, visitor):
  ret = f"https://{HOST}/"
  data = {"app": "net.klso.mealie", "return": ret, "passcode": "123456"}
  sent = visitor.post(
    f"{AUTH}/sign-in", data=data, headers={"origin": "http://auth.local"}
  )

  assert sent.status_code == 403


def test_a_return_url_must_use_its_domains_scheme(domain, visitor):
  query = f"app=net.klso.mealie&return=http://{HOST}/"

  assert visitor.get(f"{AUTH}/sign-in?{query}").status_code == 400


def test_a_local_session_cannot_sign_in_to_the_https_domain(domain, visitor):
  local_ret = "http://mealie.local/"
  sent = visitor.post(
    "http://auth.local/sign-in",
    data={"app": "net.klso.mealie", "return": local_ret, "passcode": "123456"},
    headers={"origin": "http://auth.local"},
  )
  assert sent.status_code == 303

  query = f"app=net.klso.mealie&return=https://{HOST}/"
  assert visitor.get(f"http://auth.local/sign-in?{query}").status_code == 400
  post = visitor.post(
    "http://auth.local/sign-in",
    data={"app": "net.klso.mealie", "return": f"https://{HOST}/", "passcode": "123456"},
    headers={"origin": "http://auth.local"},
  )
  assert post.status_code == 400
