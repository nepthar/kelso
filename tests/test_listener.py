import asyncio
import hashlib
import http.client
import json
import socket
import ssl
import threading
import uuid

import pytest

from kelso.daemon.https import HttpsWire, https_service
from kelso.daemon.listener import MAX_REQUEST_BYTES, Call, Dispatcher, Listener
from kelso.lib.config import load_config_file
from kelso.lib.kelsod_access import (
  Realm,
  _tokens,
  check,
  grants,
  issue,
  kelsod_certificate,
  revoke,
)

GW = "app:net.klso.kelso-gw"


async def _echo(request):
  return {"said": request.args.get("say"), "caller": request.caller}


async def _slow(request):
  await asyncio.sleep(0.2)
  return {"slow": True}


async def _refuse(request):
  raise ValueError("no such app")


async def _hang(request):
  await asyncio.sleep(3600)


async def _crash(request):
  raise KeyError(request.caller)


async def _unencodable(request):
  return {"secret": object()}


CALLS = {
  "sign_in.echo": Call(_echo, reads=True),
  "sign_in.slow": Call(_slow),
  "sign_in.hang": Call(_hang),
  "sign_in.refuse": Call(_refuse),
  "sign_in.crash": Call(_crash),
  "sign_in.unencodable": Call(_unencodable),
  "admin.stop_everything": Call(_echo),
}


@pytest.fixture
def listener():
  running = []

  def start(prepare) -> None:
    made = Listener(CALLS)
    prepare(made)
    thread = threading.Thread(target=made.run)
    thread.start()
    running.append((made, thread))
    return made, thread

  yield start
  for made, thread in running:
    if thread.is_alive():
      made.stop()
    thread.join(timeout=5)
    assert not thread.is_alive()


@pytest.fixture
def socket_path(tmp_path_factory):
  # tmp_path is past the length a socket path may have on macOS.
  path = tmp_path_factory.getbasetemp().parent / f"k{uuid.uuid4().hex[:12]}.sock"
  try:
    yield path
  finally:
    path.unlink(missing_ok=True)


def _listen_on(listener, path, granted):
  listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  listening.bind(str(path))
  listening.listen()
  return listener(lambda made: made.listen(listening, granted))


def _connect(path) -> socket.socket:
  client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  client.settimeout(5)
  client.connect(str(path))
  return client


@pytest.fixture(params=[Realm.SIGN_IN, Realm.ADMIN])
def wire(request, listener, socket_path):
  _listen_on(listener, socket_path, request.param)
  with _connect(socket_path) as client, client.makefile("rwb") as stream:
    stream.granted = request.param
    yield stream


def _send(wire, message) -> None:
  wire.write(json.dumps(message).encode() + b"\n")
  wire.flush()


def _ask(wire, message) -> dict:
  _send(wire, message)
  return json.loads(wire.readline())


def _echo_call(id=1, **more):
  return {"id": id, "do": "sign_in.echo", "caller": GW, "args": {"say": "hi"}} | more


@pytest.mark.parametrize(
  "message, answer",
  [
    (_echo_call(), {"id": 1, "result": {"said": "hi", "caller": GW}}),
    (_echo_call(do="sign_in.refuse"), {"id": 1, "error": "no such app"}),
    (_echo_call(do="sign_in.unencodable"), {"id": 1, "error": "journalctl"}),
    (_echo_call(do="sign_in.nope"), {"id": 1, "error": "does not know"}),
    (_echo_call(do="echo"), {"id": 1, "error": "<realm>.<request>"}),
    (_echo_call(do="jobs.echo"), {"id": 1, "error": "<realm>.<request>"}),
    (_echo_call(caller="someone"), {"id": 1, "error": "caller says who"}),
    ({"id": 1, "do": "sign_in.echo", "args": {}}, {"id": 1, "error": "caller says"}),
    (_echo_call(args=["hi"]), {"id": 1, "error": "args is a JSON object"}),
    (_echo_call(id="7"), {"id": "7", "error": "id is a whole number"}),
    ([1, 2], {"id": None, "error": "one JSON object on one line"}),
  ],
)
def test_a_line_with_an_id_is_answered_with_that_id_and_the_connection_stays_open(
  wire, message, answer
):
  got = _ask(wire, message)

  assert got["id"] == answer["id"]
  if "result" in answer:
    assert got == answer
  else:
    assert answer["error"] in got["error"]
  assert _ask(wire, _echo_call(id=2))["id"] == 2


def test_a_line_without_an_id_gets_no_answer(wire):
  _send(wire, {"do": "sign_in.echo", "caller": GW, "args": {"say": "unheard"}})

  assert _ask(wire, _echo_call(id=5))["id"] == 5


@pytest.mark.parametrize("do", ["sign_in.echo", "sign_in.unencodable"])
def test_a_slow_call_does_not_hold_up_the_next_on_its_connection(wire, do):
  _send(wire, _echo_call(id=1, do="sign_in.slow"))
  _send(wire, _echo_call(id=2, do=do))

  answers = [json.loads(wire.readline()) for _ in range(2)]
  assert [answer["id"] for answer in answers] == [2, 1]
  assert answers[1]["result"] == {"slow": True}


def test_a_socket_reaches_its_own_realm_and_the_admin_socket_reaches_every_realm(wire):
  got = _ask(wire, _echo_call(do="admin.stop_everything"))

  if wire.granted is Realm.ADMIN:
    assert "result" in got
  else:
    assert "sign_in access does not reach" in got["error"]


def test_a_handler_that_crashes_answers_an_error_that_holds_nothing_of_it(wire, caplog):
  got = _ask(wire, _echo_call(do="sign_in.crash"))

  assert "journalctl" in got["error"]
  assert GW not in got["error"]
  assert "KeyError" in caplog.text
  assert GW not in caplog.text


def test_stop_ends_a_call_in_flight_and_an_idle_connection(listener, socket_path):
  made, thread = _listen_on(listener, socket_path, Realm.SIGN_IN)
  with _connect(socket_path) as idle, _connect(socket_path) as busy:
    with busy.makefile("rwb") as stream:
      _send(stream, _echo_call(id=1, do="sign_in.hang"))
      assert _ask(stream, _echo_call(id=2))["id"] == 2

      made.stop()
      thread.join(timeout=2)

    assert not thread.is_alive()
    assert idle.recv(1) == b""


def test_a_service_that_fails_is_logged(listener, caplog):
  async def fails(stopping):
    raise OSError("address already in use")

  made, thread = listener(lambda made: made.also_run(fails))
  made.stop()
  thread.join(timeout=5)

  assert "address already in use" in caplog.text


def test_a_request_past_the_limit_is_answered_and_the_connection_closed(wire):
  wire.write(b'{"id": 1, "say": "' + b"x" * MAX_REQUEST_BYTES + b'"}\n')
  wire.flush()

  assert "at most" in json.loads(wire.readline())["error"]
  assert wire.readline() == b""


@pytest.fixture
def config(kelso_env):
  return load_config_file(kelso_env.config)


def _https(config, method, path, token="", body=None) -> tuple[int, dict]:
  wire = HttpsWire(Dispatcher(CALLS), lambda token: check(config, token))
  path, _, query = path.partition("?")
  scope = {
    "type": "http",
    "method": method,
    "path": path,
    "query_string": query.encode(),
    "headers": [(b"authorization", f"Bearer {token}".encode())] if token else [],
  }
  sent = []

  async def receive():
    return {"type": "http.request", "body": json.dumps(body or {}).encode()}

  async def send(message):
    sent.append(message)

  asyncio.run(wire(scope, receive, send))
  return sent[0]["status"], json.loads(sent[1]["body"])


def test_a_token_reaches_its_realm_as_the_caller_it_was_issued_to(config):
  token = issue(config, "sign_in", "kelso:harbor")

  posted = _https(config, "POST", "/sign_in.echo", token, {"id": 3, "args": {"say": 1}})
  assert posted == (200, {"id": 3, "result": {"said": 1, "caller": "kelso:harbor"}})
  got = _https(config, "GET", "/sign_in.echo?say=hi", token)
  assert got == (200, {"result": {"said": "hi", "caller": "kelso:harbor"}})
  assert _https(config, "POST", "/sign_in.refuse", token) == (
    400,
    {"error": "no such app"},
  )


@pytest.mark.parametrize(
  "method, path, body, status, said",
  [
    ("GET", "/sign_in.slow", None, 405, "send it as a POST"),
    ("PUT", "/sign_in.echo", None, 405, "GET and POST"),
    ("POST", "/admin.stop_everything", None, 403, "does not reach"),
    ("POST", "/sign_in.echo", {"caller": "cli:laptop"}, 403, "issued to kelso:harbor"),
    ("GET", "/sign_in.echo?caller=cli:laptop", None, 403, "issued to kelso:harbor"),
    ("POST", "/sign_in.nope", None, 400, "does not know"),
    ("POST", "/", None, 400, "<realm>.<request>"),
    ("POST", "/sign_in.crash", None, 500, "journalctl"),
    ("POST", "/sign_in.unencodable", None, 500, "journalctl"),
  ],
)
def test_what_a_sign_in_token_is_refused(config, method, path, body, status, said):
  token = issue(config, "sign_in", "kelso:harbor")

  got, answer = _https(config, method, path, token, body)

  assert got == status
  assert said in answer["error"]


def test_an_admin_token_reaches_every_realm(config):
  token = issue(config, "admin", "cli:laptop")

  assert _https(config, "POST", "/sign_in.echo", token)[0] == 200
  assert _https(config, "POST", "/admin.stop_everything", token)[0] == 200


def test_a_missing_wrong_or_revoked_token_is_refused(config):
  token = issue(config, "sign_in", "kelso:harbor")
  [grant] = grants(config)
  id, secret, pinned = token.split(".")

  assert (grant.realm, grant.caller) == (Realm.SIGN_IN, "kelso:harbor")
  assert secret not in config.access_tokens_path.read_text()
  assert _https(config, "POST", "/sign_in.echo")[0] == 401
  assert _https(config, "POST", "/sign_in.echo", f"{id}.wrong.{pinned}")[0] == 401
  assert _https(config, "POST", "/sign_in.echo", "nope")[0] == 401
  revoke(config, id)
  status, answer = _https(config, "POST", "/sign_in.echo", token)
  assert status == 401
  assert "kelso access new" in answer["error"]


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
def test_a_malformed_token_entry_reaches_nothing(config, held, caplog):
  token = issue(config, "sign_in", "kelso:harbor")
  id, secret, _ = token.split(".")
  sha256 = hashlib.sha256(secret.encode()).hexdigest()
  _tokens(config).write(id, held.replace("{sha256}", sha256))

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


def test_https_serves_the_certificate_a_token_pins(config, listener):
  token = issue(config, "sign_in", GW)
  cert, key = kelsod_certificate(config)
  listening = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
  listening.bind(("127.0.0.1", 0))
  listening.listen()
  port = listening.getsockname()[1]
  wire = HttpsWire(Dispatcher(CALLS), lambda token: check(config, token))
  listener(lambda made: made.also_run(https_service(wire, listening, cert, key)))

  tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
  tls.check_hostname = False
  tls.verify_mode = ssl.CERT_NONE
  conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5, context=tls)
  conn.connect()
  seen = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
  conn.request(
    "POST",
    "/sign_in.echo",
    body=json.dumps({"args": {"say": "hi"}}),
    headers={"Authorization": f"Bearer {token}"},
  )
  answer = json.loads(conn.getresponse().read())
  conn.close()

  assert seen == token.rpartition(".")[2]
  assert answer == {"result": {"said": "hi", "caller": GW}}
  assert key.stat().st_mode & 0o077 == 0
