"""Path patterns a sign-in service gives in `describe`, and matching a path to one.

Standard library only, so a gateway can carry a copy of this file as it is.
"""

import re

MAX_PATTERNS = 64
LONGEST_PATTERN = 256
MAX_STARS = 2
_SEGMENT = re.compile(r"[A-Za-z0-9._~!$&'()+,=:@*-]+")


def pattern_problem(pattern: str) -> str | None:
  if not pattern.startswith("/") or len(pattern) > LONGEST_PATTERN:
    return f"does not start with / or is over {LONGEST_PATTERN} characters"
  segments = pattern[1:].split("/")
  for i, segment in enumerate(segments):
    last = i == len(segments) - 1
    if segment == "" and last:
      continue
    if segment == "**" and last:
      continue
    if not _SEGMENT.fullmatch(segment) or segment in (".", ".."):
      return "has an empty, . or .. segment, or a character open_paths does not allow"
    if "**" in segment:
      return "has ** other than as the whole last segment"
    if segment.count("*") > MAX_STARS:
      return f"has more than {MAX_STARS} * in one segment"
  return None


def matches_every_path(pattern: str) -> bool:
  *before, last = pattern[1:].split("/")
  return last == "**" and all(segment == "*" for segment in before)


def path_matches(pattern: str, path: str, ignore_case: bool = False) -> bool:
  if ignore_case:
    pattern, path = pattern.lower(), path.lower()
  wanted = pattern[1:].split("/")
  given = path[1:].split("/") if path.startswith("/") else None
  if given is None:
    return False
  if wanted[-1] == "**":
    wanted = wanted[:-1]
    if len(given) < len(wanted):
      return False
    given = given[: len(wanted)]
  elif len(given) != len(wanted):
    return False
  return all(_segment_matches(w, g) for w, g in zip(wanted, given, strict=True))


def _segment_matches(wanted: str, given: str) -> bool:
  if "*" not in wanted:
    return wanted == given
  first, *middle, last = wanted.split("*")
  if len(given) < len(first) + len(last) + sum(map(len, middle)):
    return False
  if not given.startswith(first) or not given.endswith(last):
    return False
  rest = given[len(first) : len(given) - len(last)]
  for part in middle:
    found = rest.find(part)
    if found < 0:
      return False
    rest = rest[found + len(part) :]
  return True
