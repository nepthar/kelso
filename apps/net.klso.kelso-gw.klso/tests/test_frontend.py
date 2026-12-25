import asyncio
import json
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import frontend
import pytest
import server
from conftest import LINK_KEY, FakeFrontend, add_mealie, add_wiki, set_network
from starlette.testclient import TestClient


def hosts(fake):
  return {h["host"]: h for h in fake.config["hosts"]}


def test_startup_with_no_apps_sends_the_sign_in_host_and_direct_internet_off(
  gateway, fake_frontend
):
  asyncio.run(gateway.sync_frontend())
  assert fake_frontend.config == {
    "revision": 1,
    "domains": [{"name": "example.com", "dns_token": "test-dns-token"}],
    "auth_host": "home.example.com",
    "direct_internet": False,
    "local_off": False,
    "local_subnets": [],
    "hosts": [],
    "relay": None,
    "connectors": [],
    "rules": [],
    "lockdowns": {},
  }


def test_a_public_hostname_still_checks_for_a_browser_identity(gateway, fake_frontend):
  add_wiki(gateway, auth=False)
  set_network(
    gateway.policy, "net.klso.wiki", "wiki.example.com", scope="internet", grant="pass"
  )
  asyncio.run(gateway.push())
  assert hosts(fake_frontend)["wiki.example.com"] == {
    "host": "wiki.example.com",
    "app": "net.klso.wiki",
    "paused": False,
    "upstream": "http://10.0.0.5:41004",
    "revision": gateway.store.revisions["wiki.example.com"],
    "blocked": False,
    "take": [],
    "internet": True,
  }


@pytest.mark.parametrize(
  "sign_in",
  [None, {"kind": None, "login_paths": ["/login"]}],
)
@pytest.mark.parametrize("scope", ["any", "lan"])
def test_the_controller_sees_every_path_even_without_login_paths(
  gateway, fake_frontend, sign_in, scope
):
  gateway.store.put_route(
    "wiki.example.com",
    "net.klso.wiki",
    "example.com",
    "10.0.0.5",
    41004,
    "http",
    sign_in,
    "kelso",
  )
  set_network(
    gateway.policy, "net.klso.wiki", "wiki.example.com", scope=scope, grant="pass"
  )
  asyncio.run(gateway.push())
  wiki = hosts(fake_frontend)["wiki.example.com"]
  assert (wiki["blocked"], wiki["take"], wiki["internet"]) == (
    False,
    [],
    scope == "any",
  )


@pytest.mark.parametrize("auth", [True, False])
def test_an_app_takes_its_sign_in_headers_only_from_the_gateway(
  gateway, fake_frontend, auth
):
  add_mealie(gateway, auth=auth)
  asyncio.run(gateway.push())
  mealie = hosts(fake_frontend)["mealie.example.com"]
  assert mealie["upstream"] == "http://host.docker.internal:41003"
  assert not mealie["blocked"]
  assert mealie["take"] == ["X-Forwarded-User", "X-Mealie-Reverse-Proxy-Secret"]


def test_a_paused_app_is_marked_paused(gateway, fake_frontend):
  add_mealie(gateway)
  gateway.store.set_paused("net.klso.mealie", "mealie.example.com", True)
  asyncio.run(gateway.push())
  assert hosts(fake_frontend)["mealie.example.com"]["paused"]


def test_a_refusal_is_shown_where_the_change_was_made_and_not_resent(
  gateway, admin, api, fake_frontend
):
  add_mealie(gateway)
  asyncio.run(gateway.push())
  fake_frontend.refusal = "mealie.example.com is not under example.com"
  data = {"app": "net.klso.mealie", "host": "mealie.example.com", "paused": 1}
  refused = admin.post("/admin/routes/paused", data=data)
  assert refused.status_code == 502
  assert "the frontend refused it and keeps what it had" in refused.text
  assert "mealie.example.com is not under example.com" in refused.text
  assert gateway.store.route_settings("net.klso.mealie", "mealie.example.com").paused
  assert not hosts(fake_frontend)["mealie.example.com"]["paused"]
  for page in ("/admin/status", "/admin/rules"):
    assert "keeps what it had" in admin.get(page).text

  puts = fake_frontend.calls.count(("PUT", "/config"))
  asyncio.run(gateway.sync_frontend())
  asyncio.run(gateway.sync_frontend())
  assert fake_frontend.calls.count(("PUT", "/config")) == puts

  fake_frontend.refusal, fake_frontend.down = "", True
  assert "did not answer" in asyncio.run(gateway.push())
  fake_frontend.down = False
  asyncio.run(gateway.sync_frontend())
  assert hosts(fake_frontend)["mealie.example.com"]["paused"]
  assert "keeps what it had" not in admin.get("/admin/rules").text

  fake_frontend.restart()
  asyncio.run(gateway.sync_frontend())
  assert hosts(fake_frontend)["mealie.example.com"]["paused"]
  assert gateway.frontend.error == ""
  assert "keeps what it had" not in admin.get("/admin/status").text

  fake_frontend.down = True
  deleted = api.delete("/api/routes/mealie.example.com")
  assert deleted.status_code == 200
  assert "did not answer" in gateway.frontend.error
  assert gateway.store.route("mealie.example.com") is None
  asyncio.run(gateway.sync_frontend())
  fake_frontend.down = False
  asyncio.run(gateway.sync_frontend())
  assert fake_frontend.config["hosts"] == []


def test_a_config_refused_from_the_start_is_not_resent_until_it_changes(
  gateway, fake_frontend
):
  fake_frontend.refusal = "a host is not under example.com"
  for _ in range(3):
    asyncio.run(gateway.sync_frontend())
  assert fake_frontend.calls.count(("PUT", "/config")) == 1
  assert "a host is not under example.com" in gateway.frontend.error

  fake_frontend.refusal = ""
  add_mealie(gateway)
  assert asyncio.run(gateway.push()) == ""
  assert "mealie.example.com" in hosts(fake_frontend)


def test_a_resync_the_frontend_missed_is_no_saved_change(gateway, fake_frontend):
  fake_frontend.config = {"revision": 0}
  asyncio.run(gateway.sync_frontend())
  fake_frontend.restart()
  real = gateway.frontend._transport

  def gone_after_status(method, path, payload):
    if method == "PUT":
      raise ConnectionRefusedError(111, "Connection refused")
    return real(method, path, payload)

  gateway.frontend._transport = gone_after_status
  asyncio.run(gateway.sync_frontend())
  assert gateway.frontend.error == ""
  assert "did not answer" in gateway.frontend.unreachable
  gateway.frontend._transport = real
  asyncio.run(gateway.sync_frontend())
  assert fake_frontend.config["hosts"] == []


def test_a_route_stored_under_the_sign_in_name_is_left_out(
  gateway, fake_frontend, admin
):
  gateway.store.put_route(
    "home.example.com",
    "net.klso.wiki",
    "example.com",
    "10.0.0.5",
    41004,
    "http",
    None,
    "kelso",
  )
  add_mealie(gateway)
  asyncio.run(gateway.push())
  assert set(hosts(fake_frontend)) == {"mealie.example.com"}
  rows = admin.get("/admin/live/requests").json()["routes"]
  assert [r["host"] for r in rows] == ["home.example.com", "mealie.example.com"]


def test_a_restarted_frontend_is_sent_the_config_again(gateway, fake_frontend):
  add_mealie(gateway)
  asyncio.run(gateway.sync_frontend())
  asyncio.run(gateway.sync_frontend())
  assert fake_frontend.calls.count(("PUT", "/config")) == 1
  sent = fake_frontend.config["revision"]

  fake_frontend.restart()
  asyncio.run(gateway.sync_frontend())
  assert fake_frontend.calls.count(("PUT", "/config")) == 2
  assert fake_frontend.config["revision"] > sent
  assert "mealie.example.com" in hosts(fake_frontend)


def test_a_new_controller_never_reuses_a_revision(gateway, fake_frontend):
  fake_frontend.config = {"revision": 41}
  asyncio.run(gateway.sync_frontend())
  assert fake_frontend.config["revision"] == 42


def test_drained_counts_are_counted_once_and_again_when_the_ack_is_lost(
  gateway, fake_frontend
):
  add_mealie(gateway)
  row = {
    "client": "10.0.0.9",
    "host": "mealie.example.com",
    "app": "net.klso.mealie",
    "class": "2xx",
    "count": 3,
  }

  def counted():
    asyncio.run(gateway.sync_frontend())
    return gateway.metrics.requests[("mealie", "2xx")]

  fake_frontend.rows = [row]
  assert counted() == 3 and fake_frontend.rows == []
  assert counted() == 3

  fake_frontend.rows = [row]
  fake_frontend.lose_ack = True
  assert counted() == 9
  assert counted() == 9 and fake_frontend.rows == []
  assert sum(r for r, _ in gateway.metrics.traffic.values()) == 9

  fake_frontend.rows = [row]
  fake_frontend.down = True
  assert counted() == 9
  fake_frontend.down = False
  assert counted() == 12 and counted() == 12


class _Control(BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"
  ports: list
  fake: FakeFrontend
  keys: list

  def _answer(self):
    self.ports.append(self.client_address[1])
    self.keys.append(self.headers.get("Authorization"))
    length = int(self.headers.get("Content-Length") or 0)
    payload = json.loads(self.rfile.read(length)) if length else None
    status, body = self.fake(self.command, self.path, payload)
    if self.headers.get("Authorization") != f"Bearer {LINK_KEY}":
      status, body = 401, {}
    data = json.dumps(body).encode()
    self.send_response(status)
    self.send_header("Content-Length", str(len(data)))
    self.end_headers()
    self.wfile.write(data)

  do_GET = do_PUT = do_POST = _answer

  def log_message(self, *args):
    pass


def test_the_link_key_goes_with_every_call_over_http(monkeypatch):
  fake, keys, ports = FakeFrontend(), [], []
  handler = type("Handler", (_Control,), {"fake": fake, "keys": keys, "ports": ports})
  server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
  threading.Thread(target=server.serve_forever, daemon=True).start()
  monkeypatch.setattr(frontend, "CONTROL", server.server_address)
  try:
    ours = frontend.Frontend(LINK_KEY)
    assert ours.push({"hosts": []}) == ""
    assert ours.stale() is False and ours.status["instance"] == "first"
    assert ours.drain()["batch"] == "batch-1"
    assert keys == [f"Bearer {LINK_KEY}"] * 3
    assert len(set(ports)) == 1

    other = frontend.Frontend("not-the-key")
    assert "link key" in other.push({"hosts": []})
  finally:
    server.shutdown()
    server.server_close()

  assert "did not answer" in frontend.Frontend(LINK_KEY).push({"hosts": []})


def test_the_admin_service_answers_only_with_the_link_key(gateway):
  def asked(key):
    client = TestClient(gateway.admin, base_url="https://gw.test")
    return client.get("/admin/sign-in", headers={frontend.ADMIN_HEADER: key})

  assert asked(LINK_KEY).status_code == 200
  assert asked("guess").status_code == 404
  gateway.config.link_key = ""
  assert asked("").status_code == 404


def test_asked_to_stop_it_stores_the_last_counts_and_ends(gateway, fake_frontend):
  row = {"client": "192.0.2.7", "host": "a.example.com", "app": "", "class": "2xx"}

  async def run():
    serving = asyncio.create_task(server.serve(gateway, ports=(0, 0, 0)))
    while not fake_frontend.config:
      await asyncio.sleep(0.01)
    await asyncio.sleep(0.2)
    fake_frontend.rows.append(row | {"count": 4})
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(serving, 3)

  asyncio.run(run())
  assert sum(requests for requests, _ in gateway.metrics.traffic.values()) == 0
  assert gateway.metrics.requests[("-", "2xx")] == 4
  assert not fake_frontend.rows


def test_a_background_job_that_fails_ends_the_controller(gateway):
  async def broken():
    raise RuntimeError("broken job")

  gateway.metrics.run = broken
  with pytest.raises(ExceptionGroup) as failed:
    asyncio.run(server.serve(gateway, ports=(0, 0, 0)))
  assert failed.group_contains(RuntimeError, match="broken job")


def test_config_from_env_normalizes_auth_subdomain(monkeypatch):
  monkeypatch.setenv("GW_AUTH_SUBDOMAIN", " Home ")
  assert server.Config.from_env().auth_label == "home"


@pytest.mark.parametrize(
  ("value", "on"), [("on", True), (" True ", True), ("off", False), ("", False)]
)
def test_config_from_env_reads_the_sign_in_domain_and_direct_internet(
  monkeypatch, value, on
):
  monkeypatch.setenv("GW_SIGN_IN_DOMAIN", " Example.COM. ")
  monkeypatch.setenv("GW_DIRECT_INTERNET", value)
  monkeypatch.setenv("GW_EXTRA_LAN_SUBNETS", " 100.64.0.0/10, fd7a:115c:a1e0::/48 \n")
  cfg = server.Config.from_env()
  assert cfg.sign_in_domain == "example.com" and cfg.direct_internet is on
  assert cfg.extra_lan_subnets == ("100.64.0.0/10", "fd7a:115c:a1e0::/48")


@pytest.mark.parametrize(
  ("method", "path", "calls"),
  [
    ("GET", "/status", 2),
    ("PUT", "/config", 2),
    ("POST", "/rules/preview", 2),
    ("POST", "/drain", 1),
  ],
)
def test_retry_only_safe_requests_on_reused_connections(
  monkeypatch, method, path, calls
):
  seen = []

  class Handler(_Control):
    def answer(self):
      self.rfile.read(int(self.headers.get("Content-Length") or 0))
      seen.append(self.path)
      if len(seen) == 2:
        self.close_connection = True
        return
      self.send_response(200)
      self.send_header("Content-Length", "0")
      self.end_headers()

    do_GET = do_PUT = do_POST = answer

  with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as control:
    threading.Thread(target=control.serve_forever, daemon=True).start()
    monkeypatch.setattr(frontend, "CONTROL", control.server_address)
    ours = frontend.Frontend(LINK_KEY)
    try:
      ours.call("GET", "/status")
      if calls == 1:
        with pytest.raises(frontend.Unreachable):
          ours.call(method, path, {})
      else:
        assert ours.call(method, path, {}) == {}
      assert seen == ["/status"] + [path] * calls
    finally:
      ours._worker.conn.close()
      control.shutdown()
