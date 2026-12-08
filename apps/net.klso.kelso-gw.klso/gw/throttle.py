"""Wrong-passcode limits: sliding 60-second windows of failed attempts, in memory.

One bucket per (client address, app) and one per app. While either is full,
sign-in refuses every attempt without checking it.
"""

import logging
import math
import os
import time
from collections import deque

log = logging.getLogger("kelso.gw")
WINDOW = 60
PER_ADDRESS = int(os.environ.get("GW_ATTEMPTS_PER_MINUTE") or 5)
PER_APP = int(os.environ.get("GW_ATTEMPTS_PER_MINUTE_GLOBAL") or 20)

failures: dict[object, deque] = {}


def _buckets(address, app):
  return [((address, app), PER_ADDRESS), (app, PER_APP)]


def _recent(key, now):
  times = failures.get(key)
  if not times:
    return ()
  while times and now - times[0] >= WINDOW:
    times.popleft()
  if not times:
    failures.pop(key, None)
    return ()
  return times


def wait(address, app):
  """Seconds until an attempt from this address on this app is checked again."""
  now = time.monotonic()
  waits = [
    WINDOW - (now - times[-limit])
    for key, limit in _buckets(address, app)
    if len(times := _recent(key, now)) >= limit
  ]
  return math.ceil(max(waits)) if waits else 0


def fail(address, app):
  now = time.monotonic()
  for key in [k for k, t in failures.items() if not t or now - t[-1] >= WINDOW]:
    del failures[key]
  for key, limit in _buckets(address, app):
    times = failures.setdefault(key, deque())
    while times and now - times[0] >= WINDOW:
      times.popleft()
    times.append(now)
    if len(times) == limit:
      who = f"address={address}" if isinstance(key, tuple) else "address=any"
      log.warning("lockout app=%s %s count=%d window=%ds", app, who, limit, WINDOW)
