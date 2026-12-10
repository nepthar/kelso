"""Wrong-guess limits: sliding 60-second windows of failed attempts, in memory.

One bucket per app for its passcodes, one per domain account username for
its password, and one for the admin password. While a bucket is full, sign-in refuses every attempt on it
without checking it. A visitor's address plays no part.
"""

import asyncio
import logging
import math
import time
from collections import deque

log = logging.getLogger("kelso.gw")
WINDOW = 60


# The bucket for the admin password. A tuple, so it takes the password limit.
ADMIN = ("admin",)


def account(username: str):
  """The bucket for a domain account's password."""
  return ("account", username[:64])


class Throttle:
  """Sliding-window limits by bucket, with bounded concurrent checks."""

  def __init__(self, limit_of, *, max_concurrent: int = 2, on_lockout=None):
    self._limit_of = limit_of
    self._on_lockout = on_lockout
    self.failures: dict[object, deque] = {}
    # Few concurrent checks so a burst cannot get past the throttle before the
    # first fails, and scrypt's 16 MB each stays bounded.
    self._checking = asyncio.Semaphore(max_concurrent)

  def wait(self, bucket) -> int:
    """Seconds until an attempt on this bucket is checked again."""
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
    """(seconds the throttle makes this attempt wait, what `verify()` found if it ran)."""
    async with self._checking:
      if wait := self.wait(bucket):
        return wait, None
      found = await verify()
      if not found:
        self.fail(bucket)
      return 0, found
