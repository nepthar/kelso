import json
import socket
import threading

import pytest

from kelso.daemon.hot_path import MAX_REQUEST_BYTES, HotPath


def _refuse(request):
  raise ValueError("no such app")


def _crash(request):
  raise KeyError("secret-in-a-traceback")


HANDLERS = {
  "echo": lambda request: {"said": request["say"]},
  "refuse": _refuse,
  "crash": _crash,
}


@pytest.fixture(params=[socket.AF_UNIX, socket.AF_INET])
def wire(request, tmp_path_factory):
  listening = socket.socket(request.param, socket.SOCK_STREAM)
  if request.param == socket.AF_UNIX:
    # tmp_path is past the length a socket path may have on macOS.
    path = tmp_path_factory.getbasetemp().parent / f"hot{id(listening):x}.sock"
    listening.bind(str(path))
  else:
    listening.bind(("127.0.0.1", 0))
  listening.listen()
  hot_path = HotPath(HANDLERS)
  thread = threading.Thread(target=hot_path.run, args=([listening],))
  thread.start()
  client = socket.socket(request.param, socket.SOCK_STREAM)
  client.settimeout(5)
  client.connect(listening.getsockname())
  with client, client.makefile("rwb") as stream:
    yield stream
  hot_path.stop()
  thread.join(timeout=5)
  assert not thread.is_alive()
  if request.param == socket.AF_UNIX:
    path.unlink()


def _ask(wire, line: bytes) -> dict:
  wire.write(line + b"\n")
  wire.flush()
  return json.loads(wire.readline())


@pytest.mark.parametrize(
  "line, result",
  [
    (b'{"do": "echo", "say": "hi"}', {"said": "hi"}),
    (b'{"do": "refuse"}', {"error": "no such app"}),
    (
      b'{"do": "frobnicate"}',
      {"error": "kelso does not know the request 'frobnicate'"},
    ),
    (b'{"do": ["echo"]}', {"error": "kelso does not know the request ['echo']"}),
    (b'{"say": "hi"}', {"error": "kelso does not know the request None"}),
    (b"[1, 2]", {"error": "A request is one JSON object on one line"}),
    (b"GET /apps HTTP/1.1", {"error": "A request is one JSON object on one line"}),
  ],
)
def test_one_line_is_answered_with_one_line_and_the_connection_stays_open(
  wire, line, result
):
  assert _ask(wire, line) == result
  assert _ask(wire, b'{"do": "echo", "say": "again"}') == {"said": "again"}


def test_a_handler_that_crashes_answers_an_error_that_holds_nothing_of_it(wire):
  result = _ask(wire, b'{"do": "crash"}')

  assert "journalctl" in result["error"]
  assert "secret" not in result["error"]


def test_a_request_past_the_limit_is_answered_and_the_connection_closed(wire):
  result = _ask(wire, b'{"do": "echo", "say": "' + b"x" * MAX_REQUEST_BYTES + b'"}')

  assert "at most" in result["error"]
  assert wire.readline() == b""
