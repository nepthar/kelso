"""Wrong-passcode limits: sliding 60-second windows of failed attempts, in memory.

One bucket per (client address, bucket) and one global bucket per bucket name.
While either is full, sign-in refuses every attempt without checking it.
"""

import asyncio
import logging
import math
import time
from collections import deque

log = logging.getLogger("kelso.gw")
WINDOW = 60


class Throttle:
  """Per-address and global sliding-window throttle with bounded concurrent checks."""

  def __init__(self, limits, *, max_concurrent: int = 2):
    self._limits = limits
    self.failures: dict[object, deque] = {}
    # Few concurrent checks so a burst cannot get past the throttle before the
    # first fails, and scrypt's 16 MB each stays bounded.
    self._checking = asyncio.Semaphore(max_concurrent)

  def _buckets(self, address, bucket):
    per_address, per_bucket = self._limits()
    return [((address, bucket), per_address), (bucket, per_bucket)]

  def _recent(self, key, now):
    times = self.failures.get(key)
    if not times:
      return ()
    while times and now - times[0] >= WINDOW:
      times.popleft()
    if not times:
      self.failures.pop(key, None)
      return ()
    return times

  def wait(self, address, bucket) -> int:
    """Seconds until an attempt from this address on this bucket is checked again."""
    now = time.monotonic()
    waits = [
      WINDOW - (now - times[-limit])
      for key, limit in self._buckets(address, bucket)
      if len(times := self._recent(key, now)) >= limit
    ]
    return math.ceil(max(waits)) if waits else 0

  def fail(self, address, bucket) -> None:
    now = time.monotonic()
    for key in [k for k, t in self.failures.items() if not t or now - t[-1] >= WINDOW]:
      del self.failures[key]
    for key, limit in self._buckets(address, bucket):
      times = self.failures.setdefault(key, deque())
      while times and now - times[0] >= WINDOW:
        times.popleft()
      times.append(now)
      if len(times) == limit:
        who = f"address={address}" if isinstance(key, tuple) else "address=any"
        log.warning("lockout app=%s %s count=%d window=%ds", bucket, who, limit, WINDOW)

  async def check(self, address, bucket, verify):
    """(seconds the throttle makes this attempt wait, what `verify()` found if it ran)."""
    async with self._checking:
      if wait := self.wait(address, bucket):
        return wait, None
      found = await verify()
      if not found:
        self.fail(address, bucket)
      return 0, found
