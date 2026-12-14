"""A client that signed in to the app itself carries the app's token. The
gateway asks the app's own check path whether the token is real, straight at the
route's upstream, and remembers the answer by a hash, in memory only.
"""

import asyncio
import hashlib
import http.client
import ssl
import time
from typing import Literal, NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit

from shared import Shared

VALID_SECONDS = 300
REFUSED_SECONDS = 30
TIMEOUT = 5
KEPT = 10_000
# A stranger picks the token, and a probe holds a thread until the app answers.
AT_ONCE = 4
# Apps on https serve kelso's self-signed certificates, as for the proxy.
ANY_CERT = ssl._create_unverified_context()


class Token(NamedTuple):
  kind: Literal["header", "query"]
  name: str
  value: str


def tokens_of(check, headers, uri: str) -> tuple[Token, ...]:
  found = [Token("header", n, v) for n in check.headers if (v := headers.get(n))]
  asked: dict[str, str] = {}
  for name, value in parse_qsl(urlsplit(uri).query):
    asked.setdefault(name, value)
  found += [Token("query", n, v) for n in check.query if (v := asked.get(n))]
  return tuple(found)


def _probe(upstream: str, host: str, path: str, tokens: tuple[Token, ...]) -> int:
  parts = urlsplit(upstream)
  # The host the proxy would send, for an app that answers only to its own name.
  headers = {"Host": host} | {t.name: t.value for t in tokens if t.kind == "header"}
  if query := [(t.name, t.value) for t in tokens if t.kind == "query"]:
    path += ("&" if "?" in path else "?") + urlencode(query)
  if parts.scheme == "https":
    conn = http.client.HTTPSConnection(parts.netloc, timeout=TIMEOUT, context=ANY_CERT)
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
    self._kept: dict[bytes, tuple[bool, float]] = {}
    self._asking = Shared()
    self._probing = asyncio.Semaphore(AT_ONCE)

  # A hash, so a kept answer holds no token and a long one takes no more room.
  @staticmethod
  def key(upstream: str, host: str, path: str, tokens: tuple[Token, ...]) -> bytes:
    return hashlib.sha256(repr((upstream, host, path, tokens)).encode()).digest()

  def known(self, key: bytes) -> bool | None:
    kept = self._kept.get(key)
    if kept is None:
      return None
    if kept[1] < time.monotonic():
      del self._kept[key]
      return None
    return kept[0]

  def asking(self, key: bytes) -> bool:
    return key in self._asking

  async def ask(
    self, upstream: str, host: str, path: str, tokens: tuple[Token, ...]
  ) -> bool:
    key = self.key(upstream, host, path, tokens)
    return await self._asking.ask(
      key, lambda: self._ask(key, upstream, host, path, tokens)
    )

  async def _ask(self, key: bytes, *probe) -> bool:
    try:
      async with self._probing:
        status = await asyncio.to_thread(self._probe, *probe)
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
