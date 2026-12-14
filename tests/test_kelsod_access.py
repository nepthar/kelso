import hashlib
import http.client
import json
import shutil
import socket
import ssl
import threading
import time

import pytest
from starlette.testclient import WebSocketDenialResponse

from kelso.daemon.server import _server
from kelso.lib.config import load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.lib.kelsod_access import (
  Realm,
  _tokens,
  check,
  grants,
  issue,
  kelsod_certificate,
  revoke,
)
from tests.kelsod import kelsod_client

GW = "app:net.klso.kelso-gw"
SIGN_IN = ("POST", "/sign-in")
APPS = ("GET", "/apps")
METRICS = ("GET", "/metrics")
ICON = ("GET", "/apps/nope/icon")


@pytest.fixture
def config(kelso_env):
  return load_config_file(kelso_env.config)


@pytest.fixture
def as_realm(config):
  def client(realm, **kw):
    return kelsod_client(lambda: KelsoCtx(config), realm, **kw)

  return client


@pytest.fixture
def over_https(as_realm):
  return as_realm(None, base_url="https://testserver")


def _call(client, endpoint, **headers):
  method, path = endpoint
  body = {"do": "apps"} if path == "/sign-in" else None
  return client.request(method, path, json=body, headers=headers)


@pytest.mark.parametrize(
  "realm, endpoint, status",
  [
    (Realm.ADMIN, ("GET", "/version"), 200),
    (Realm.SIGN_IN, SIGN_IN, 200),
    (Realm.APP, METRICS, 200),
    (Realm.APP, ICON, 404),
    (Realm.ADMIN, SIGN_IN, 200),
    (Realm.ADMIN, METRICS, 200),
    (Realm.ADMIN, ICON, 404),
    (Realm.SIGN_IN, APPS, 403),
    (Realm.SIGN_IN, METRICS, 403),
    (Realm.APP, APPS, 403),
    (Realm.APP, SIGN_IN, 403),
    (Realm.APP, ("GET", "/openapi.json"), 403),
    (None, METRICS, 403),
    (None, ("GET", "/version"), 403),
  ],
)
def test_a_socket_reaches_its_own_realm_and_the_admin_socket_every_realm(
  as_realm, realm, endpoint, status
):
  got = _call(as_realm(realm), endpoint)

  assert got.status_code == status, got.text
  if status == 403 and realm:
    assert f"which this {realm} access does not reach" in got.json()["error"]


@pytest.mark.parametrize("realm", [Realm.SIGN_IN, Realm.APP])
def test_a_shell_is_refused_outside_the_admin_realm(as_realm, realm):
  with pytest.raises(WebSocketDenialResponse) as refused:
    with as_realm(realm).websocket_connect("ws://127.0.0.1/host/shell?started_by=t"):
      pass

  assert refused.value.status_code == 403
  assert "is in the admin realm" in refused.value.json()["error"]


@pytest.mark.parametrize("caller", ["someone", "app:", "ui:laptop"])
def test_a_malformed_caller_is_refused(as_realm, caller):
  got = _call(as_realm(Realm.ADMIN), ("GET", "/version"), **{"Kelso-Caller": caller})

  assert got.status_code == 400
  assert "Kelso-Caller is app:<app id>" in got.json()["error"]


def _bearer(token):
  return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
  "realm, endpoint, caller, status",
  [
    ("sign_in", SIGN_IN, None, 200),
    ("sign_in", SIGN_IN, "kelso:harbor", 200),
    ("sign_in", SIGN_IN, "cli:laptop", 403),
    ("sign_in", APPS, None, 403),
    ("sign_in", METRICS, None, 403),
    ("admin", APPS, None, 200),
    ("admin", SIGN_IN, None, 200),
    ("admin", METRICS, None, 200),
  ],
)
def test_a_token_reaches_its_realm_as_its_caller(
  config, over_https, realm, endpoint, caller, status
):
  headers = _bearer(issue(config, realm, "kelso:harbor"))
  if caller:
    headers["Kelso-Caller"] = caller

  got = _call(over_https, endpoint, **headers)

  assert got.status_code == status, got.text
  if caller and status == 403:
    assert "issued to kelso:harbor, not cli:laptop" in got.json()["error"]


def test_a_missing_wrong_or_revoked_token_is_refused(config, over_https):
  token = issue(config, "sign_in", "kelso:harbor")
  id, secret, pinned = token.split(".")
  [grant] = grants(config)
  revoked = issue(config, "sign_in", "kelso:harbor")
  revoke(config, revoked.partition(".")[0])

  assert (grant.realm, grant.caller) == (Realm.SIGN_IN, "kelso:harbor")
  assert secret not in config.access_tokens_path.read_text()
  for headers in (
    {},
    {"Authorization": token},
    _bearer(f"{id}.wrong.{pinned}"),
    _bearer("nope"),
    _bearer(revoked),
  ):
    got = _call(over_https, SIGN_IN, **headers)
    assert got.status_code == 401
    assert "`kelso access new sign_in <caller>`" in got.json()["error"]


@pytest.mark.parametrize(
  "held",
  [
    "not json",
    '"a string"',
    '["sign_in"]',
    '{"realm": "sign_in", "caller": "kelso:harbor"}',
    '{"realm": "jobs", "caller": "kelso:harbor", "sha256": "{sha256}"}',
  ],
)
def test_a_malformed_token_entry_reaches_nothing(config, over_https, held, caplog):
  token = issue(config, "admin", "kelso:harbor")
  id, secret, _ = token.split(".")
  sha256 = hashlib.sha256(secret.encode()).hexdigest()
  _tokens(config).write(id, held.replace("{sha256}", sha256))

  assert _call(over_https, SIGN_IN, **_bearer(token)).status_code == 401
  assert check(config, token) is None
  assert grants(config) == []
  assert f"kelso access revoke {id}" in caplog.text


@pytest.mark.parametrize(
  "realm, caller", [("jobs", "cli:laptop"), ("admin", "laptop"), ("admin", "ui:x")]
)
def test_a_token_is_issued_only_for_a_realm_and_a_caller_kelso_knows(
  config, realm, caller
):
  with pytest.raises(ValueError):
    issue(config, realm, caller)
  assert not config.access_tokens_path.exists() or grants(config) == []


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_https_serves_the_certificate_a_token_pins(config, as_realm):
  token = issue(config, "sign_in", GW)
  cert, key = kelsod_certificate(config)
  listening = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
  listening.bind(("127.0.0.1", 0))
  listening.listen()
  port = listening.getsockname()[1]
  server = _server(as_realm(None).app, ssl_certfile=cert, ssl_keyfile=key)
  served = threading.Thread(target=server.run, kwargs={"sockets": [listening]})
  served.start()
  try:
    while not server.started and served.is_alive():
      time.sleep(0.01)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.check_hostname = False
    tls.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5, context=tls)
    conn.connect()
    seen = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
    headers = _bearer(token) | {"Content-Type": "application/json"}
    conn.request("POST", "/sign-in", body='{"do": "apps"}', headers=headers)
    answer = conn.getresponse()
    body = json.loads(answer.read())
    conn.close()
  finally:
    server.should_exit = True
    served.join(timeout=5)

  assert seen == token.rpartition(".")[2]
  assert (answer.status, body) == (200, {"apps": []})
  assert key.stat().st_mode & 0o077 == 0
