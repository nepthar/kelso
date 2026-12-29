import re
import shutil
import socket
import ssl
import threading
import urllib.error
import urllib.request
from http.server import HTTPServer
from urllib.parse import urlencode

import pytest

from kelso.cli.system import firstrun
from kelso.cli.system.firstrun import Setup, _handler, serve

WORDS = [f"word{i}" for i in range(1, 13)]


def answers(setup, **changed):
  a, b = setup.ask
  fields = {"word_a": WORDS[a], "word_b": WORDS[b]}
  return {**fields, "password": "long enough", "again": "long enough", **changed}


def test_the_right_words_and_a_password_finish_setup():
  saved = []
  setup = Setup(WORDS, saved.append)
  assert setup.submit(answers(setup, word_a=f" {WORDS[setup.ask[0]].upper()} ")) is None
  assert saved == ["long enough"] and setup.done


def test_a_wrong_word_is_refused_and_two_others_are_asked():
  saved = []
  setup = Setup(WORDS, saved.append)
  setup._pick = lambda: [10, 11]
  asked = [i + 1 for i in setup.ask]
  error = setup.submit(answers(setup, word_a="nope"))
  assert f"not words {asked[0]} and {asked[1]}" in error
  assert setup.ask == [10, 11]
  assert saved == [] and not setup.done


def test_a_short_or_mistyped_password_is_refused():
  saved = []
  setup = Setup(WORDS, saved.append)
  assert "at least 8" in setup.submit(answers(setup, password="short", again="short"))
  assert "not the same" in setup.submit(answers(setup, again="long enough?"))
  assert saved == [] and not setup.done


def fetch(url, data=None, context=None):
  body = urlencode(data).encode() if data else None
  try:
    with urllib.request.urlopen(url, body, timeout=5, context=context) as response:
      return response.status, response.read().decode()
  except urllib.error.HTTPError as e:
    return e.code, e.read().decode()


def test_the_page_answers_only_to_its_code():
  saved = []
  setup = Setup(WORDS, saved.append)
  httpd = HTTPServer(("127.0.0.1", 0), _handler(setup))
  served = threading.Thread(target=lambda: [httpd.handle_request() for _ in range(4)])
  served.start()
  url = f"http://127.0.0.1:{httpd.server_port}/"
  try:
    assert fetch(url)[0] == 403
    assert fetch(url, {**answers(setup), "code": "guess"})[0] == 403
    assert saved == [] and not setup.done

    status, page = fetch(f"{url}?code={setup.code}")
    assert status == 200
    assert f"Word {setup.ask[0] + 1}" in page
    assert not any(word in page for word in WORDS)

    status, page = fetch(url, {**answers(setup), "code": setup.code})
    assert status == 200 and "password has been saved" in page
    assert "<style>" in page and "<link" not in page
    assert saved == ["long enough"] and setup.done
  finally:
    served.join(timeout=10)
    httpd.server_close()


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_the_page_is_served_over_https_with_its_own_certificate(tmp_path):
  saved = []
  setup = Setup(WORDS, saved.append)
  httpd = serve(setup, "127.0.0.1", tmp_path)
  served = threading.Thread(target=lambda: [httpd.handle_request() for _ in range(2)])
  served.start()
  url = f"https://127.0.0.1:{httpd.server_port}/?code={setup.code}"
  try:
    with pytest.raises(urllib.error.URLError, match="CERTIFICATE_VERIFY_FAILED"):
      fetch(url)
    trusting = ssl.create_default_context(cafile=tmp_path / "cert.pem")
    status, page = fetch(url, context=trusting)
    assert status == 200 and "Word " in page
  finally:
    served.join(timeout=10)
    httpd.server_close()


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_an_unfinished_page_closes_and_says_how_to_go_on(monkeypatch, capsys):
  monkeypatch.setattr(firstrun, "WAIT_SECONDS", 0.05)
  saved = []
  with pytest.raises(RuntimeError, match="not finished") as stopped:
    firstrun.ask_in_browser(WORDS, "127.0.0.1", saved.append)
  assert "kelso config kelso-ui admin_pass=-" in str(stopped.value)
  assert saved == []
  [port] = re.findall(r"https://127\.0\.0\.1:(\d+)/", capsys.readouterr().out)
  with pytest.raises(ConnectionRefusedError):
    socket.create_connection(("127.0.0.1", int(port)), timeout=5)


def test_a_password_that_could_not_be_saved_is_not_called_saved():
  def save(password):
    raise RuntimeError("the disk is full")

  setup = Setup(WORDS, save)
  assert "the disk is full" in setup.submit(answers(setup))
  assert not setup.done
