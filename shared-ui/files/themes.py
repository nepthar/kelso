# Each is static/themes/<id>.css; the first is what an install starts with.
THEMES = {"light": "Light", "dark": "Dark"}


def pick(chosen):
  return chosen if chosen in THEMES else next(iter(THEMES))
