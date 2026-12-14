import json
import socket
import threading
import uuid

import pytest

import apps

CALLER = "app:net.klso.kelso-gw"


@pytest.fixture
def kelsod_line(gateway, tmp_path_factory):
  # tmp_path is past the length a socket path may have on macOS.
  path = tmp_path_factory.getbasetemp().parent / f"g{uuid.uuid4().hex[:12]}.sock"
  listening = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  listening.bind(str(path))
  listening.listen()
  heard = []

  def serve(reply: dict | None) -> None:
    conn, _ = listening.accept()
    with conn, conn.makefile("rwb") as wire:
      heard.append(json.loads(wire.readline()))
      if reply is not None:
        wire.write(json.dumps(reply).encode() + b"\n")
        wire.flush()

  def ask(reply: dict | None) -> dict:
    server = threading.Thread(target=serve, args=(reply,))
    server.start()
    kelsod = apps.Kelsod(gateway.store, caller=CALLER, socket_path=str(path))
    try:
      return kelsod._ask({"do": "apps"})
    finally:
      server.join(timeout=5)

  ask.heard = heard
  yield ask
  listening.close()
  path.unlink(missing_ok=True)


def test_a_call_is_one_line_and_its_result_comes_back_bare(kelsod_line):
  assert kelsod_line({"id": 1, "result": {"apps": ["mealie"]}}) == {"apps": ["mealie"]}
  assert kelsod_line.heard == [
    {"id": 1, "do": "sign_in.apps", "caller": CALLER, "args": {}}
  ]


@pytest.mark.parametrize(
  "reply, said",
  [
    ({"id": 1, "error": "no such app"}, "no such app"),
    (None, "kelsod closed the connection without answering"),
  ],
)
def test_kelsod_refusing_or_hanging_up_is_an_error(kelsod_line, reply, said):
  with pytest.raises(RuntimeError, match=said):
    kelsod_line(reply)


def test_an_api_address_without_a_token_is_refused_before_connecting(gateway):
  kelsod = apps.Kelsod(gateway.store, caller=CALLER, api_url="https://kelso:9801")

  with pytest.raises(RuntimeError, match="sign_in_api_token=-"):
    kelsod._ask({"do": "apps"})
