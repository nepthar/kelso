"""While a bucket is full, every attempt on it is refused unchecked. A
visitor's address plays no part.
"""

import asyncio
import logging
import math
import time
from collections import deque

log = logging.getLogger("kelso.gw")
WINDOW = 60


# A tuple, so it takes the password limit.
ADMIN = ("admin",)


def account(username: str):
  return ("account", username[:64])


class Throttle:
  def __init__(self, limit_of, *, max_concurrent: int = 2, on_lockout=None):
    self._limit_of = limit_of
    self._on_lockout = on_lockout
    self.failures: dict[object, deque] = {}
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
    for key in [k for k, t in self.failures.items() if not t or now - t[-1] >= WINDOW]:
      del self.failures[key]
    times = self.failures.setdefault(bucket, deque())
    while times and now - times[0] >= WINDOW:
      times.popleft()
    times.append(now)
    limit = self._limit_of(bucket)
    if len(times) == limit:
      log.warning("lockout bucket=%s count=%d window=%ds", bucket, limit, WINDOW)
      if self._on_lockout:
        self._on_lockout()

  async def check(self, bucket, verify):
    async with self._checking:
      if wait := self.wait(bucket):
        return wait, None
      found = await verify()
      if not found:
        self.fail(bucket)
      return 0, found
