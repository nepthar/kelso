import json
import os
from pathlib import Path

from themes import pick

PATH = Path(os.environ.get("KELSO_UI_SETTINGS", "/settings/settings.json"))


def load():
  try:
    values = json.loads(PATH.read_text())
  except FileNotFoundError:
    return {}
  except ValueError as e:
    values = e
  match values:
    case dict():
      return values
    case _:
      raise RuntimeError(
        f"{PATH} is not a settings file. Save in Settings to replace it, or delete it."
      )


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
  return pick(chosen)
