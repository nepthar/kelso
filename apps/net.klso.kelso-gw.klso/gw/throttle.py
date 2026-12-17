"""Two guards against guessing. Each kind of attempt is limited per address; a
visitor picks its address, so each kind's addresses share a fixed number of
bins, hashed with a salt made at start. Apart from those, the frontend counts
each denied request from the internet once, toward a lockdown, which closes one
app to the internet, or toward a ban of its address.
"""

import asyncio
import hashlib
import ipaddress
import logging
import math
import secrets
import time
from datetime import UTC, datetime
from enum import Enum, auto
from typing import NamedTuple

log = logging.getLogger("kelso.gw")
WINDOW = 60
BINS = 4096
LOCKDOWN_WINDOW = 600
# What a lockdown of the gateway's own sign-in is kept under, beside app ids.
SIGN_IN = "sign-in"


class Kind(Enum):
  PASSWORD = auto()
  ADMIN = auto()
  # Requests to login paths, and tokens an app's check refuses.
  LOGIN = auto()


# Per address, each minute.
LIMITS = {Kind.PASSWORD: 5, Kind.ADMIN: 5, Kind.LOGIN: 20}


class LockedDown(Exception):
  def __init__(self, name: str, left: int):
    super().__init__(name, left)
    self.name = name
    self.left = left


def address_key(address: str) -> str:
  try:
    ip = ipaddress.ip_address(address)
  except ValueError:
    return address
  if ip.version == 4:
    return str(ip)
  if ip.ipv4_mapped:
    return str(ip.ipv4_mapped)
  # One IPv6 visitor usually holds a whole /64.
  return str(ipaddress.IPv6Network((int(ip) >> 64 << 64, 64)))


class Throttle:
  def __init__(self, *, max_concurrent: int = 2, on_lockout=None):
    self.limits = dict(LIMITS)
    self._on_lockout = on_lockout
    self.salt = secrets.token_bytes(16)
    # Each is [count, window start]. Apart per kind, so a flood of one kind
    # cannot fill the bins of another.
    self.bins = {kind: [[0, -math.inf] for _ in range(BINS)] for kind in Kind}
    # Few concurrent checks so a burst cannot get past the throttle before the
    # first fails, and scrypt's 16 MB each stays bounded.
    self._checking = asyncio.Semaphore(max_concurrent)

  # key is web.throttle_key's: the visitor's address_key and where it came from.
  def _bin(self, kind: Kind, key: str) -> list:
    digest = hashlib.blake2b(key.encode(), key=self.salt, digest_size=8).digest()
    return self.bins[kind][int.from_bytes(digest) % BINS]

  def wait(self, kind: Kind, key: str) -> int:
    count, start = self._bin(kind, key)
    left = WINDOW - (time.monotonic() - start)
    if left <= 0 or count < self.limits[kind]:
      return 0
    return math.ceil(left)

  def fail(self, kind: Kind, key: str) -> None:
    entry = self._bin(kind, key)
    now = time.monotonic()
    if now - entry[1] >= WINDOW:
      entry[:] = [0, now]
    entry[0] += 1
    if entry[0] == self.limits[kind]:
      log.warning(
        "lockout kind=%s address=%s count=%d window=%ds",
        kind.name.lower(),
        key,
        entry[0],
        WINDOW,
      )
      if self._on_lockout:
        self._on_lockout()

  def count(self, kind: Kind, key: str) -> int:
    if wait := self.wait(kind, key):
      return wait
    self.fail(kind, key)
    return 0

  # `before` runs when a check's turn comes, so a lockdown reached while it
  # waited refuses it by raising LockedDown.
  async def check(self, kind: Kind, key: str, verify, *, before=None):
    async with self._checking:
      if before:
        before()
      if wait := self.wait(kind, key):
        return wait, None
      found = await verify()
      if not found:
        self.fail(kind, key)
      return 0, found


class _Deadline(NamedTuple):
  monotonic: float
  utc: str


# In memory only: a restart ends them all.
class Closures:
  def __init__(self, what: str, settings, *, on_close=None):
    self._what = what
    self._settings = settings
    self._on_close = on_close
    self._until: dict[str, _Deadline] = {}

  def left(self, key: str) -> int:
    until = self._until.get(key)
    if until is None:
      return 0
    left = until.monotonic - time.monotonic()
    if left <= 0:
      del self._until[key]
      return 0
    return math.ceil(left)

  def close(self, key: str, why: str = "") -> None:
    if self.left(key):
      return
    minutes = self._settings()["lockdown_minutes"]
    # A changing expiry makes the frontend re-register unchanged relay filters.
    self._until[key] = _Deadline(
      time.monotonic() + minutes * 60,
      datetime.fromtimestamp(time.time() + minutes * 60, UTC).isoformat(),
    )
    log.warning("%s %s minutes=%d%s", self._what, key, minutes, why)
    if self._on_close:
      self._on_close(key)

  def lift(self, key: str) -> None:
    if self._until.pop(key, None) is not None:
      log.info("%s lifted %s", self._what, key)

  def current(self) -> dict[str, int]:
    return {key: left for key in list(self._until) if (left := self.left(key))}

  def deadlines(self) -> dict[str, str]:
    return {key: self._until[key].utc for key in self.current()}


# By app id or SIGN_IN.
class Lockdowns(Closures):
  def __init__(self, settings, *, on_close=None):
    super().__init__("lockdown", settings, on_close=on_close)
    # Each is [count, window start].
    self._failures: dict[str, list] = {}

  # The frontend decides what counts, and that one address adds only a share.
  def fail(self, key: str, times: int = 1) -> None:
    if self.left(key):
      return
    entry = self._failures.setdefault(key, [0, -math.inf])
    now = time.monotonic()
    if now - entry[1] >= LOCKDOWN_WINDOW:
      entry[:] = [0, now]
    entry[0] += times
    if entry[0] < self._settings()["lockdown_failures"]:
      return
    del self._failures[key]
    self.close(key, f" denied={entry[0]} window={LOCKDOWN_WINDOW}s")

  def lift(self, key: str) -> None:
    self._failures.pop(key, None)
    super().lift(key)
