import asyncio
import json
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import frontend
import pytest
import server
from conftest import LINK_KEY, FakeFrontend, add_mealie, add_wiki
from starlette.testclient import TestClient


def hosts(fake):
  return {h["host"]: h for h in fake.config["hosts"]}


def test_startup_with_no_apps_sends_the_sign_in_host_and_direct_internet_off(
  gateway, fake_frontend
):
  asyncio.run(gateway.sync_frontend())
  assert fake_frontend.config == {
    "revision": 1,
    "domain": "example.com",
    "auth_host": "home.example.com",
    "direct_internet": False,
    "hosts": [],
    "relay": None,
    "connectors": [],
    "rules": [],
  }


def test_an_open_app_on_the_internet_is_not_asked_about(gateway, fake_frontend):
  add_wiki(gateway, auth=False)
  gateway.store.set_internet("net.klso.wiki", True, False)
  asyncio.run(gateway.push())
  assert hosts(fake_frontend)["wiki.example.com"] == {
    "host": "wiki.example.com",
    "app": "net.klso.wiki",
    "paused": False,
    "upstream": "http://10.0.0.5:41004",
    "ask": False,
    "auth": False,
    "take": [],
    "internet": True,
  }


@pytest.mark.parametrize(
  "sign_in, internet",
  [(None, False), ({"level": None, "login_paths": ["/login"]}, True)],
)
def test_an_open_app_off_the_internet_or_with_logins_is_asked_about(
  gateway, fake_frontend, sign_in, internet
):
  gateway.store.put_route(
    "wiki", "net.klso.wiki", "example.com", "10.0.0.5", 41004, "http", sign_in, "kelso"
  )
  gateway.store.set_auth("net.klso.wiki", False)
  gateway.store.set_internet("net.klso.wiki", internet, False)
  asyncio.run(gateway.push())
  wiki = hosts(fake_frontend)["wiki.example.com"]
  assert (wiki["ask"], wiki["auth"], wiki["take"]) == (True, False, [])


@pytest.mark.parametrize("auth", [True, False])
def test_an_app_takes_its_sign_in_headers_only_from_the_gateway(
  gateway, fake_frontend, auth
):
  add_mealie(gateway, auth=auth)
  gateway.store.set_internet("net.klso.mealie", True, False)
  asyncio.run(gateway.push())
  mealie = hosts(fake_frontend)["mealie.example.com"]
  assert mealie["upstream"] == "http://host.docker.internal:41003"
  assert (mealie["ask"], mealie["auth"]) == (auth, auth)
  assert mealie["take"] == ["X-Forwarded-User", "X-Mealie-Reverse-Proxy-Secret"]


def test_a_paused_app_is_marked_paused(gateway, fake_frontend):
  add_mealie(gateway)
  gateway.store.set_paused("net.klso.mealie", True)
  asyncio.run(gateway.push())
  assert hosts(fake_frontend)["mealie.example.com"]["paused"]


def test_a_refusal_is_shown_where_the_change_was_made_and_not_resent(
  gateway, admin, api, fake_frontend
):
  add_mealie(gateway)
  asyncio.run(gateway.push())
  fake_frontend.refusal = "mealie.example.com is not under example.com"
  data = {"app": "net.klso.mealie", "on": 0}
  refused = admin.post("/admin/routes/auth", data=data)
  assert refused.status_code == 502
  assert "the frontend refused it and keeps what it had" in refused.text
  assert "mealie.example.com is not under example.com" in refused.text
  assert not gateway.store.access("net.klso.mealie").auth
  assert hosts(fake_frontend)["mealie.example.com"]["auth"]
  assert "keeps what it had" in admin.get("/admin/status").text

  puts = fake_frontend.calls.count(("PUT", "/config"))
  asyncio.run(gateway.sync_frontend())
  asyncio.run(gateway.sync_frontend())
  assert fake_frontend.calls.count(("PUT", "/config")) == puts

  fake_frontend.refusal = ""
  fake_frontend.restart()
  asyncio.run(gateway.sync_frontend())
  assert not hosts(fake_frontend)["mealie.example.com"]["auth"]
  assert gateway.frontend.error == ""
  assert "keeps what it had" not in admin.get("/admin/status").text

  fake_frontend.down = True
  deleted = api.delete("/api/routes/mealie")
  assert deleted.status_code == 200
  assert "did not answer" in gateway.frontend.error
  assert gateway.store.route("mealie") is None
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


def test_a_route_stored_under_the_sign_in_name_is_left_out(gateway, fake_frontend):
  gateway.store.put_route(
    "home", "net.klso.wiki", "example.com", "10.0.0.5", 41004, "http", None, "kelso"
  )
  add_mealie(gateway)
  asyncio.run(gateway.push())
  assert set(hosts(fake_frontend)) == {"mealie.example.com"}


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
  fake: FakeFrontend
  keys: list

  def _answer(self):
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
  fake, keys = FakeFrontend(), []
  handler = type("Handler", (_Control,), {"fake": fake, "keys": keys})
  server = HTTPServer(("127.0.0.1", 0), handler)
  threading.Thread(target=server.serve_forever, daemon=True).start()
  monkeypatch.setattr(frontend, "CONTROL", server.server_address)
  try:
    ours = frontend.Frontend(LINK_KEY)
    assert ours.push({"hosts": []}) == ""
    assert ours.stale() is False and ours.status["instance"] == "first"
    assert ours.drain()["batch"] == "batch-1"
    assert keys == [f"Bearer {LINK_KEY}"] * 3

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


def test_refused_then_unreachable_still_delivers_fixed_config(gateway, fake_frontend):
  asyncio.run(gateway.sync_frontend())
  fake_frontend.refusal = "bad route"
  assert "refused" in asyncio.run(gateway.push())
  assert gateway.frontend.refused_by == fake_frontend.instance

  # Operator fixes the config while the same frontend instance is transiently down.
  fake_frontend.refusal = ""
  real = gateway.frontend._transport

  def down(method, path, payload):
    raise ConnectionRefusedError(111, "Connection refused")

  gateway.frontend._transport = down
  assert "did not answer" in asyncio.run(gateway.push())
  assert gateway.frontend.refused_by is None
  assert gateway.frontend.undelivered is True

  # When the same instance comes back, the fixed config is delivered on the next sync.
  gateway.frontend._transport = real
  add_mealie(gateway)
  asyncio.run(gateway.sync_frontend())
  assert "mealie.example.com" in hosts(fake_frontend)
  assert gateway.frontend.error == ""


def test_config_from_env_normalizes_auth_subdomain(monkeypatch):
  monkeypatch.setenv("GW_DOMAIN", " Example.COM ")
  monkeypatch.setenv("GW_AUTH_SUBDOMAIN", " Home ")
  cfg = server.Config.from_env()
  assert cfg.auth_host == "home.example.com"


def test_shutdown_flushes_metrics_even_when_frontend_hangs(
  gateway, fake_frontend, monkeypatch
):
  row = {"client": "192.0.2.7", "host": "a.example.com", "app": "", "class": "2xx"}
  gateway.metrics.count([row | {"count": 7}], time.time())

  real = gateway.frontend._transport

  def hang_on_drain(method, path, payload):
    if path == "/drain":
      time.sleep(5)
    return real(method, path, payload)

  async def run():
    serving = asyncio.create_task(server.serve(gateway, ports=(0, 0, 0)))
    while not fake_frontend.config:
      await asyncio.sleep(0.01)
    gateway.frontend._transport = hang_on_drain
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(serving, 6)

  asyncio.run(run())
  assert sum(requests for requests, _ in gateway.metrics.traffic.values()) == 0
  assert gateway.metrics.requests[("-", "2xx")] == 7
