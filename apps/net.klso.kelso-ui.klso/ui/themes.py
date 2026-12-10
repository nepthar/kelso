"""The themes, and which one a page gets."""

# Each is static/themes/<id>.css; the first is what an install starts with.
THEMES = {"light": "Light", "dark": "Dark"}


def pick(chosen):
  """`chosen` if it is a theme, otherwise the one an install starts with."""
  return chosen if chosen in THEMES else next(iter(THEMES))
