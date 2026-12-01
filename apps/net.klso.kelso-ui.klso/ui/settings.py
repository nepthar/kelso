import json
import os
from pathlib import Path

PATH = Path(os.environ.get("KELSO_UI_SETTINGS", "/settings/settings.json"))
# Each is static/themes/<id>.css; the first is what an install starts with.
THEMES = {"light": "Light", "dark": "Dark"}


def load():
  try:
    values = json.loads(PATH.read_text())
  except FileNotFoundError:
    return {}
  except ValueError as e:
    values = e
  if not isinstance(values, dict):
    raise RuntimeError(
      f"{PATH} is not a settings file. Save in Settings to replace it, or delete it."
    )
  return values


def save(values):
  temp = PATH.with_suffix(".tmp")
  try:
    temp.write_text(json.dumps(values, indent=2))
    temp.replace(PATH)
  except OSError as e:
    raise OSError(
      f"Cannot write {PATH}: {e.strerror}. Set KELSO_UI_SETTINGS to a writable file."
    ) from e


def theme():
  try:
    chosen = load().get("theme")
  except RuntimeError:
    chosen = None
  return chosen if chosen in THEMES else next(iter(THEMES))
