"""Two guards against guessing. Each kind of attempt is limited per address; a
visitor picks its address, so each kind's addresses share a fixed number of
bins, hashed with a salt made at start. Failures from the internet that get
past those limits count toward a lockdown, which closes one app to the internet.
Requests the frontend refused count toward one that closes everything to it.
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
# And what a lockdown of everything from the internet is kept under.
INTERNET = "internet"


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


# In memory only: a restart lifts every lockdown.
class Lockdowns:
  def __init__(self, settings, *, on_lockdown=None):
    self._settings = settings
    self._on_lockdown = on_lockdown
    # By app id, SIGN_IN or INTERNET; each is [count, window start].
    self._failures: dict[str, list] = {}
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

  def fail(self, key: str, times: int = 1) -> None:
    if not times or self.left(key):
      return
    entry = self._failures.setdefault(key, [0, -math.inf])
    now = time.monotonic()
    if now - entry[1] >= LOCKDOWN_WINDOW:
      entry[:] = [0, now]
    entry[0] += times
    limit = "lockdown_refusals" if key == INTERNET else "lockdown_failures"
    if entry[0] < self._settings()[limit]:
      return
    minutes = self._settings()["lockdown_minutes"]
    del self._failures[key]
    # A changing expiry makes the frontend re-register unchanged relay filters.
    self._until[key] = _Deadline(
      now + minutes * 60,
      datetime.fromtimestamp(time.time() + minutes * 60, UTC).isoformat(),
    )
    log.warning(
      "lockdown %s failures=%d window=%ds minutes=%d",
      key,
      entry[0],
      LOCKDOWN_WINDOW,
      minutes,
    )
    if self._on_lockdown:
      self._on_lockdown(key)

  def lift(self, key: str) -> None:
    self._failures.pop(key, None)
    if self._until.pop(key, None) is not None:
      log.info("lockdown lifted %s", key)

  def locked(self) -> dict[str, int]:
    return {key: left for key in list(self._until) if (left := self.left(key))}

  def app_deadlines(self) -> dict[str, str]:
    ours = (SIGN_IN, INTERNET)
    return {key: self._until[key].utc for key in self.locked() if key not in ours}

  def closed_until(self) -> str | None:
    return self._until[INTERNET].utc if self.left(INTERNET) else None
