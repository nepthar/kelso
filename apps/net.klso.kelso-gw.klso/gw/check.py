"""A client that signed in to the app itself carries the app's token. The
gateway asks the app's own check path whether the token is real, straight at the
route's upstream, and remembers the answer by the token's hash, in memory only.
"""

import asyncio
import hashlib
import http.client
import ssl
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

VALID_SECONDS = 300
REFUSED_SECONDS = 30
TIMEOUT = 5
KEPT = 10_000

Token = tuple[str, str, str]


def token_of(check, headers, uri: str) -> Token | None:
  for name in check.headers:
    if value := headers.get(name):
      return "header", name, value
  asked = dict(parse_qsl(urlsplit(uri).query))
  for name in check.query:
    if value := asked.get(name):
      return "query", name, value
  return None


def _probe(upstream: str, path: str, token: Token) -> int:
  kind, name, value = token
  parts = urlsplit(upstream)
  headers = {}
  if kind == "header":
    headers[name] = value
  else:
    path += ("&" if "?" in path else "?") + urlencode({name: value})
  if parts.scheme == "https":
    # Apps on https serve kelso's self-signed certificates, as for the proxy.
    conn = http.client.HTTPSConnection(
      parts.netloc, timeout=TIMEOUT, context=ssl._create_unverified_context()
    )
  else:
    conn = http.client.HTTPConnection(parts.netloc, timeout=TIMEOUT)
  try:
    conn.request("GET", path, headers=headers)
    return conn.getresponse().status
  finally:
    conn.close()


class Checks:
  def __init__(self, probe=_probe):
    self._probe = probe
    self._kept: dict[tuple, tuple[bool, float]] = {}
    self._asking: dict[tuple, asyncio.Task] = {}

  @staticmethod
  def _key(host: str, token: Token) -> tuple:
    kind, name, value = token
    return host, kind, name.lower(), hashlib.sha256(value.encode()).digest()

  def known(self, host: str, token: Token) -> bool | None:
    key = self._key(host, token)
    kept = self._kept.get(key)
    if kept is None:
      return None
    if kept[1] < time.monotonic():
      del self._kept[key]
      return None
    return kept[0]

  def asking(self, host: str, token: Token) -> bool:
    return self._key(host, token) in self._asking

  async def ask(self, host: str, upstream: str, path: str, token: Token) -> bool:
    key = self._key(host, token)
    task = self._asking.get(key)
    if task is None:
      task = asyncio.ensure_future(self._ask(key, upstream, path, token))
      self._asking[key] = task
      task.add_done_callback(lambda done: self._asked(key, done))
    # Shielded: one waiter cancelling must not fail the others.
    return await asyncio.shield(task)

  def _asked(self, key, task: asyncio.Task) -> None:
    del self._asking[key]
    # Else asyncio reports a failure every waiter gave up on as unhandled.
    if not task.cancelled():
      task.exception()

  async def _ask(self, key, upstream: str, path: str, token: Token) -> bool:
    try:
      status = await asyncio.to_thread(self._probe, upstream, path, token)
    except (OSError, http.client.HTTPException) as e:
      raise RuntimeError(f"its check path did not answer: {e}") from e
    if 200 <= status < 300:
      valid = True
    elif status in (401, 403):
      valid = False
    else:
      raise RuntimeError(f"its check path answered {status}")
    now = time.monotonic()
    if len(self._kept) >= KEPT:
      self._kept = {k: v for k, v in self._kept.items() if v[1] >= now}
    if len(self._kept) >= KEPT:
      self._kept.clear()
    self._kept[key] = (valid, now + (VALID_SECONDS if valid else REFUSED_SECONDS))
    return valid
