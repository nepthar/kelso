"""Kelso's own apps: shipped inside the package, copied out to a repo folder.

The folder is a git repository only kelso commits to, once per kelso, so a
change someone else made there is seen before the folder is replaced.
"""

import shutil
from pathlib import Path

import kelso
from kelso.lib import git
from kelso.lib.config import Config

STAPLES = "staples"
_COMMIT = "kelso "
# There while the folder is being replaced: a copy cut short is kelso's own mess.
_REPLACING = ".git/kelso-replacing"
_SKIP = shutil.ignore_patterns("__pycache__", ".venv", ".pytest_cache", ".DS_Store")


def source() -> Path:
  here = Path(__file__).resolve().parents[1]
  for path in (here / "_apps", here.parent / "apps"):
    if path.is_dir():
      return path
  raise RuntimeError(
    "This install is missing kelso's own apps; reinstall kelso with `uv tool install`"
  )


def _kelso_made(folder: Path) -> bool:
  if not (folder / ".git").is_dir():
    return not any(folder.iterdir())
  if (folder / _REPLACING).exists():
    return True
  if git.uncommitted(folder):
    return False
  try:
    return git.git("log", "-1", "--format=%s", cwd=folder).startswith(_COMMIT)
  except RuntimeError:
    return True


def refresh(config: Config) -> Path | None:
  """Replace the staples repo's folder with this kelso's apps; None if unchanged.

  Raises ValueError, replacing nothing, when the folder holds a change kelso
  did not make.
  """
  repo = config.repos.get(STAPLES)
  if repo is None or repo.mirrored:
    return None
  folder = repo.path
  folder.mkdir(parents=True, exist_ok=True)
  if not _kelso_made(folder):
    local = config.repos_root / "local"
    raise ValueError(
      f"{folder} has changes kelso did not make, so kelso's own apps were left "
      f"as they are and may not load on kelso {kelso.VERSION}. Move what you "
      f"want to keep to {local}, delete {folder}, then run "
      f"`kelso system update --post`."
    )
  if not (folder / ".git").is_dir():
    git.git("init", "-q", cwd=folder)
  (folder / _REPLACING).touch()
  for child in folder.iterdir():
    if child.name == ".git":
      continue
    shutil.rmtree(child) if child.is_dir() else child.unlink()
  shutil.copytree(source(), folder, ignore=_SKIP, dirs_exist_ok=True)
  changed = git.commit_all(folder, f"{_COMMIT}{kelso.VERSION}")
  (folder / _REPLACING).unlink()
  return folder if changed else None
