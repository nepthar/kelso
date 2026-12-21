"""A client that signed in to the app itself carries the app's token. The
gateway asks the app's own check path whether the token is real, straight at the
route's upstream, and remembers the answer by a hash, in memory only.
"""

import asyncio
import hashlib
import http.client
import re
import ssl
import time
from typing import Literal, NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit

from shared import Shared

VALID_SECONDS = 300
REFUSED_SECONDS = 30
TIMEOUT = 5
KEPT = 10_000
# Clients on the Status page: how many, and how long after their last request.
SHOWN = 500
SHOWN_SECONDS = 3600
# A stranger picks the token, and a probe holds a thread until the app answers.
AT_ONCE = 4
# Questions waiting for one of those, each holding the token it asks about.
WAITING = 32
# No app's token is this long, and sorting its words is work on the event loop.
LONGEST = 4096
# Apps on https serve kelso's self-signed certificates, as for the proxy.
ANY_CERT = ssl._create_unverified_context()


class Token(NamedTuple):
  kind: Literal["header", "query"]
  name: str
  value: str


class TooMany(Exception):
  def __init__(self, wait: int):
    super().__init__(wait)
    self.wait = wait


class Busy(Exception):
  pass


def tokens_of(check, headers, uri: str) -> tuple[Token, ...]:
  found = [Token("header", n, v) for n in check.headers if (v := headers.get(n))]
  asked: dict[str, str] = {}
  for name, value in parse_qsl(urlsplit(uri).query):
    asked.setdefault(name, value)
  found += [Token("query", n, v) for n in check.query if (v := asked.get(n))]
  return tuple(t for t in found if len(t.value) <= LONGEST)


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


class Client(NamedTuple):
  host: str
  address: str
  # The first word of each User-Agent it sent, such as "Swiftfin/2".
  agents: list[str]
  first_seen: float
  last_seen: float


class Checks:
  def __init__(self, probe=_probe):
    self._probe = probe
    # By host and address, for the Status page only: an address is no identity.
    self._clients: dict[tuple[str, str], Client] = {}
    self._kept: dict[bytes, tuple[bool, float]] = {}
    self._asking = Shared()
    self._probing = asyncio.Semaphore(AT_ONCE)

  # A hash, so a kept answer holds no token and a long one takes no more room.
  # A header's words are sorted first: Swiftfin writes the fields of its
  # Authorization header in a new order on each request, and the scheme stays
  # with whichever comes first.
  @staticmethod
  def key(upstream: str, host: str, path: str, tokens: tuple[Token, ...]) -> bytes:
    same = tuple(
      (t.name, sorted(re.split(r"[,\s]+", t.value)) if t.kind == "header" else t.value)
      for t in tokens
    )
    return hashlib.sha256(repr((upstream, host, path, same)).encode()).digest()

  def known(self, key: bytes) -> bool | None:
    kept = self._kept.get(key)
    if kept is None:
      return None
    if kept[1] < time.monotonic():
      del self._kept[key]
      return None
    return kept[0]

  def passed(self, host: str, address: str, agent: str) -> None:
    now = time.time()
    client = self._clients.get((host, address))
    if client is None or client.last_seen < now - SHOWN_SECONDS:
      if len(self._clients) >= SHOWN:
        self._clients = {(c.host, c.address): c for c in self.clients()}
      if len(self._clients) >= SHOWN:
        return
      client = Client(host, address, [], now, now)
    name = (agent.split(None, 1) or [""])[0][:40]
    if name and name not in client.agents and len(client.agents) < 4:
      client.agents.append(name)
    self._clients[host, address] = client._replace(last_seen=now)

  def clients(self) -> list[Client]:
    since = time.time() - SHOWN_SECONDS
    recent = [c for c in self._clients.values() if c.last_seen >= since]
    return sorted(recent, key=lambda c: -c.last_seen)

  # `wait` and `fail` are the asker's throttle. They run inside the shared
  # question, which outlives a client that hangs up: a burst is refused once
  # the first few fail, and a refusal counts whoever is still listening. An app
  # that is down fails no one: only AT_ONCE and WAITING hold its askers back.
  async def ask(
    self, upstream, host, path, tokens: tuple[Token, ...], *, wait, fail
  ) -> bool:
    # First, so that no one over a limit holds a place in the queue.
    if left := wait():
      raise TooMany(left)
    key = self.key(upstream, host, path, tokens)
    if key not in self._asking and len(self._asking) >= WAITING:
      raise Busy
    return await self._asking.ask(
      key, lambda: self._ask(key, wait, fail, upstream, host, path, tokens)
    )

  async def _ask(self, key: bytes, wait, fail, *probe) -> bool:
    async with self._probing:
      if left := wait():
        raise TooMany(left)
      try:
        status = await asyncio.to_thread(self._probe, *probe)
      except (OSError, http.client.HTTPException) as e:
        raise RuntimeError(f"its check path did not answer: {e}") from e
    if 200 <= status < 300:
      valid = True
    elif status in (401, 403):
      valid = False
      fail()
    else:
      raise RuntimeError(f"its check path answered {status}")
    now = time.monotonic()
    if len(self._kept) >= KEPT:
      self._kept = {k: v for k, v in self._kept.items() if v[1] >= now}
    if len(self._kept) >= KEPT:
      self._kept.clear()
    self._kept[key] = (valid, now + (VALID_SECONDS if valid else REFUSED_SECONDS))
    return valid
