"""While a bucket is full, every attempt on it is refused unchecked. Only an
app's login paths count a visitor's address.
"""

import asyncio
import ipaddress
import logging
import math
import time
from collections import OrderedDict, deque

log = logging.getLogger("kelso.gw")
WINDOW = 60
MAX_BUCKETS = 10_000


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


class Throttle:
  def __init__(
    self,
    limit_of,
    *,
    max_concurrent: int = 2,
    on_lockout=None,
    max_buckets: int = MAX_BUCKETS,
  ):
    self._limit_of = limit_of
    self._on_lockout = on_lockout
    self._max_buckets = max_buckets
    # Least recently failed first.
    self.failures: OrderedDict[object, deque] = OrderedDict()
    # Few concurrent checks so a burst cannot get past the throttle before the
    # first fails, and scrypt's 16 MB each stays bounded.
    self._checking = asyncio.Semaphore(max_concurrent)

  def wait(self, bucket) -> int:
    now = time.monotonic()
    times = self.failures.get(bucket)
    while times and now - times[0] >= WINDOW:
      times.popleft()
    limit = self._limit_of(bucket)
    if not times or len(times) < limit:
      return 0
    return math.ceil(WINDOW - (now - times[-limit]))

  def fail(self, bucket) -> None:
    now = time.monotonic()
    while self.failures:
      oldest = next(iter(self.failures.values()))
      if oldest and now - oldest[-1] < WINDOW:
        break
      self.failures.popitem(last=False)
    times = self.failures.pop(bucket, None) or deque()
    while times and now - times[0] >= WINDOW:
      times.popleft()
    times.append(now)
    self.failures[bucket] = times
    if len(self.failures) > self._max_buckets:
      self.failures.popitem(last=False)
    limit = self._limit_of(bucket)
    if len(times) == limit:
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
