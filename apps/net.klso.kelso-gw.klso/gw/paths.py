"""Where a form may send the browser back to."""


def local_path(value):
  """`value` if it is a path on this site, otherwise None."""
  # Browsers drop tabs and newlines and read \ as /: /<tab>/x and /\x are off-site.
  if not value.startswith("/") or "\\" in value or value[1:2] == "/":
    return None
  if any(ord(c) < 32 or ord(c) == 127 for c in value):
    return None
  return value
