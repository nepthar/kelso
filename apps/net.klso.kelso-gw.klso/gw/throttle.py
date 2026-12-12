"""While a bucket is full, every attempt on it is refused unchecked. A visitor
picks the keys of account and address buckets, so those share a fixed number of
bins, hashed with a salt made at start: visitors in one bin are limited together.
"""

import asyncio
import hashlib
import ipaddress
import logging
import math
import secrets
import time

log = logging.getLogger("kelso.gw")
WINDOW = 60
BINS = 4096


ADMIN = ("admin",)


def account(username: str):
  return ("account", username[:64])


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


def login(app_id: str, address: str):
  return ("login", app_id, address_key(address))


def logins(app_id: str):
  return ("login", app_id)


def setting(bucket) -> str:
  if isinstance(bucket, str) or bucket[0] == "login" and len(bucket) == 3:
    return "passcode_attempts_per_minute"
  if bucket[0] == "login":
    return "login_attempts_per_app_per_minute"
  return "password_attempts_per_minute"


def _binned(bucket) -> bool:
  return isinstance(bucket, tuple) and (bucket[0] == "account" or len(bucket) == 3)


class Throttle:
  def __init__(self, limit_of, *, max_concurrent: int = 2, on_lockout=None):
    self._limit_of = limit_of
    self._on_lockout = on_lockout
    self.salt = secrets.token_bytes(16)
    # Each is [count, window start].
    self.bins = [[0, -math.inf] for _ in range(BINS)]
    self.failures: dict[object, list] = {}
    # Few concurrent checks so a burst cannot get past the throttle before the
    # first fails, and scrypt's 16 MB each stays bounded.
    self._checking = asyncio.Semaphore(max_concurrent)

  def _entry(self, bucket) -> list:
    if _binned(bucket):
      digest = hashlib.blake2b(repr(bucket).encode(), key=self.salt, digest_size=8)
      return self.bins[int.from_bytes(digest.digest()) % BINS]
    return self.failures.get(bucket, [0, -math.inf])

  def wait(self, bucket) -> int:
    count, start = self._entry(bucket)
    left = WINDOW - (time.monotonic() - start)
    if left <= 0 or count < self._limit_of(bucket):
      return 0
    return math.ceil(left)

  def fail(self, bucket) -> None:
    entry = self._entry(bucket)
    if not _binned(bucket):
      self.failures.setdefault(bucket, entry)
    now = time.monotonic()
    if now - entry[1] >= WINDOW:
      entry[:] = [0, now]
    entry[0] += 1
    limit = self._limit_of(bucket)
    if entry[0] == limit:
      log.warning("lockout bucket=%s count=%d window=%ds", bucket, limit, WINDOW)
      if self._on_lockout:
        self._on_lockout()

  def count(self, *buckets) -> int:
    if wait := max(self.wait(bucket) for bucket in buckets):
      return wait
    for bucket in buckets:
      self.fail(bucket)
    return 0

  async def check(self, bucket, verify):
    async with self._checking:
      if wait := self.wait(bucket):
        return wait, None
      found = await verify()
      if not found:
        self.fail(bucket)
      return 0, found
