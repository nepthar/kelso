import os
import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from kelso.lib.apps import AppID
from kelso.lib.spec import AppSpec
from kelso.lib.util import same_path

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

KLSO_SUFFIX = ".klso"
KLSO_MD_SUFFIX = ".klso.md"

KLSO_MD_CUTOFF_KB = 128

# Groups: language, path, and an optional ":+x".
KLSO_MD_FILE_PATTERN = re.compile(r'^```(\w*)\s+klso_path="([^"]+?)(:\+x)?"\s*$')


class KelsoApp:
  SUFFIX = ""

  path: Path
  app_id: AppID

  def files(self) -> Iterator[Path]: ...

  def app_spec(self) -> AppSpec: ...

  def extract_to(self, target: Path): ...


class BundleFolder(KelsoApp):
  SUFFIX = KLSO_SUFFIX

  def __init__(self, path: Path, app_id: AppID):
    self.path = path
    self.app_id = app_id

  def files(self) -> Iterator[Path]:
    return self.path.rglob("*")

  def app_spec(self) -> AppSpec:
    return AppSpec.from_file(self.path / "manifest.toml", self.app_id)

  def extract_to(self, target: Path):
    target.mkdir(parents=True, exist_ok=True)
    shutil.copytree(self.path, target, dirs_exist_ok=True)


@dataclass(frozen=True)
class MdFile:
  path: str
  executable: bool
  content: str


@dataclass(frozen=True)
class MdFileList:
  files: list[MdFile]
  unclosed_block: bool


class BundleMdFile(KelsoApp):
  SUFFIX = KLSO_MD_SUFFIX

  def __init__(self, path: Path, app_id: AppID, files: list[MdFile]):
    self.path = path
    self.app_id = app_id
    self._files = files

  def files(self) -> Iterator[Path]:
    return (Path(file.path) for file in self._files)

  def app_spec(self) -> AppSpec:
    for md_file in self._files:
      if md_file.path == "manifest.toml":
        return AppSpec.from_bytes(md_file.content.encode(), self.app_id, self.path)
    raise ValueError(f"{self.path.name} is missing a manifest.toml file")

  def extract_to(self, target: Path):
    target.mkdir(parents=True, exist_ok=True)
    for md_file in self._files:
      dest = target / md_file.path
      dest.parent.mkdir(parents=True, exist_ok=True)
      dest.write_text(md_file.content + "\n")
      if md_file.executable:
        dest.chmod(dest.stat().st_mode | 0o111)


def app_id_from_path(path: Path) -> AppID:
  if path.name.endswith(KLSO_MD_SUFFIX):
    if not path.is_file():
      raise ValueError(f"{path} is not a file")
    return AppID(path.name.removesuffix(KLSO_MD_SUFFIX))
  if not path.is_dir():
    raise ValueError(f"{path} is not a directory")
  if path.suffix != KLSO_SUFFIX:
    raise ValueError(f"{path} is not a bundle: directory name must end in .klso")
  if not (path / "manifest.toml").is_file():
    raise ValueError(f"{path} is not a bundle: missing manifest.toml")
  return AppID(path.stem)


def is_pathlike(raw: str) -> bool:
  return (
    os.sep in raw
    or raw.startswith(("~", "."))
    or raw.endswith((KLSO_SUFFIX, KLSO_MD_SUFFIX))
  )


def could_be_bundle(path: Path) -> bool:
  if path.is_dir():
    return (
      path.name.endswith(BundleFolder.SUFFIX) and (path / "manifest.toml").is_file()
    )
  if path.is_file():
    return path.name.endswith(BundleMdFile.SUFFIX)
  return False


def scan_bundles(path: Path) -> Iterator[tuple[str, Path]]:
  if not path.is_dir():
    return
  for entry in sorted(path.iterdir()):
    if not could_be_bundle(entry):
      continue
    name = entry.name
    # Longest suffix first
    for suffix in (KLSO_MD_SUFFIX, KLSO_SUFFIX):
      if name.endswith(suffix):
        yield name.removesuffix(suffix), entry.relative_to(path)
        break


def manifest_text(path: Path) -> str:
  if path.is_dir():
    try:
      return (path / "manifest.toml").read_text()
    except OSError:
      return ""
  if path.name.endswith(KLSO_MD_SUFFIX):
    try:
      files = extract_md_files(path.read_text())
    except OSError:
      return ""
    for md_file in files.files:
      if md_file.path == "manifest.toml":
        return md_file.content
  return ""


def bundle_text(path: Path) -> str:
  if path.name.endswith(KLSO_MD_SUFFIX):
    try:
      return path.read_text()
    except OSError:
      return ""
  return manifest_text(path)


def load_bundle(path: Path) -> KelsoApp:
  if not could_be_bundle(path):
    raise ValueError(
      f"{path.name} does not seem to be a valid kelso app. An app is a .klso "
      f"folder holding a manifest.toml, or a .klso.md file."
    )

  name = path.name

  if name.endswith(BundleFolder.SUFFIX):
    # Known: If name ends with .klso after could_be_bundle, it has a toml file.
    return load_bundle_folder(path, AppID(name.removesuffix(BundleFolder.SUFFIX)))

  if name.endswith(BundleMdFile.SUFFIX):
    return load_bundle_md(path, AppID(name.removesuffix(BundleMdFile.SUFFIX)))

  raise ValueError(f"{path.name} is not a valid kelso app.")


def load_bundle_folder(path: Path, app_id: AppID) -> BundleFolder:
  if not path.is_dir():
    raise ValueError(f"{path.name} is not a directory")
  if not (path / "manifest.toml").is_file():
    raise ValueError(f"{path.name} is not a valid kelso app: missing manifest.toml")

  return BundleFolder(path, app_id)


def extract_md_files(content: str) -> MdFileList:
  files = []

  current_path = None
  current_content = []
  ex = False

  for line in content.splitlines():
    if current_path is None:
      match = KLSO_MD_FILE_PATTERN.match(line)
      if match:
        current_path = match.group(2)
        ex = bool(match.group(3))
        current_content = []
    else:
      if line.strip() == "```":
        files.append(
          MdFile(path=current_path, executable=ex, content="\n".join(current_content))
        )
        current_path = None
        current_content = []
        ex = False
      else:
        current_content.append(line)

  if current_path is not None:
    files.append(
      MdFile(path=current_path, executable=ex, content="\n".join(current_content))
    )
    unclosed_block = True
  else:
    unclosed_block = False

  return MdFileList(files=files, unclosed_block=unclosed_block)


def load_bundle_md(path: Path, app_id: AppID) -> BundleMdFile:
  with open(path) as f:
    content = f.read()
  return BundleMdFile(path, app_id, md_bundle_files(path.name, content))


def md_bundle_files(name: str, content: str) -> list[MdFile]:
  size_kb = len(content.encode()) / 1024
  if size_kb > KLSO_MD_CUTOFF_KB:
    raise ValueError(
      f"{name} is too large to load as a .klso.md file ({size_kb} > {KLSO_MD_CUTOFF_KB})kb; "
      f"make it a .klso folder instead"
    )

  files = extract_md_files(content)

  problems = []
  if files.unclosed_block:
    problems.append(f"{name} has an unclosed file block {files.files[-1].path}")
  if not files.files:
    problems.append(f"{name} does not contain any files")
  if not any(f.path == "manifest.toml" for f in files.files):
    problems.append(f"{name} is missing a manifest.toml file")

  for md_file in files.files:
    p = Path(md_file.path)
    if p.is_absolute():
      problems.append(f"{name} has absolute file paths ({p})")
    if ".." in p.parts:
      problems.append(f"{name} has files paths that traverse up ({p})")
    if len(md_file.content) == 0:
      problems.append(f"{name} has empty file ({p})")

  if problems:
    raise ValueError(f"{name} invalid .klso.md file: {', '.join(problems)}")

  return files.files


@dataclass(frozen=True)
class CatalogEntry:
  app_id: AppID
  path: Path
  # None for a bundle outside every repo.
  repo: str | None


@dataclass(frozen=True)
class Inventory:
  loaded: frozenset[AppID]
  # Every app with kept config -> the bundle it was last loaded from, if known.
  origins: dict[AppID, Path | None]
  # Every repo's bundles: repos in config.toml order, then by app id.
  catalog: tuple[CatalogEntry, ...]

  def app_id(self, name: str, *, prefer_loaded: bool = False, repo: str = "") -> AppID:
    known = self.loaded | set(self.origins) | {e.app_id for e in self.catalog}
    if repo:
      known = {e.app_id for e in self.catalog if e.repo == repo}
    found: list[AppID] = []
    for ids in (self.loaded, known) if prefer_loaded else (known,):
      found = [i for i in ids if i == name] or sorted(i for i in ids if i.stem == name)
      if found:
        break
    if len(found) == 1:
      return found[0]
    where = f" in repo {repo}" if repo else ""
    if not found:
      raise ValueError(
        f'No app matching "{name}" found{where}. `kelso ps` lists loaded apps, '
        f"and `kelso repo list` the apps in each repo."
      )
    listed = ", ".join(f"{i} ({self._where(i)})" for i in found)
    raise ValueError(
      f'Multiple apps matching "{name}" found{where}: {listed}. '
      f"Name the one you mean in full, or as <app>@<repo>."
    )

  def _where(self, app_id: AppID) -> str:
    if app_id in self.loaded:
      return "loaded"
    repos = [e.repo for e in self.catalog if e.app_id == app_id and e.repo]
    return f"repo {', '.join(repos)}" if repos else "not loaded"

  def bundle(self, app_id: AppID, repo: str = "") -> CatalogEntry | None:
    entries = [e for e in self.catalog if e.app_id == app_id]
    if repo:
      entries = [e for e in entries if e.repo == repo]
      if not entries:
        raise ValueError(
          f"Repo {repo} does not carry {app_id}; "
          f"`kelso repo list` shows what each repo carries"
        )
    else:
      origin = self.origins.get(app_id)
      if origin is not None and origin.exists():
        return next(
          (e for e in entries if same_path(e.path, origin)),
          CatalogEntry(app_id, origin, None),
        )
    if len(entries) > 1:
      lines = "\n".join(f"  {e.repo}: {e.path}" for e in entries)
      raise ValueError(
        f'Multiple bundles found for "{app_id}":\n{lines}\n'
        f"Name the one you mean as {app_id}@<repo>, or by its path."
      )
    return entries[0] if entries else None

  def contested(self) -> dict[AppID, list[str]]:
    repos: dict[AppID, list[str]] = {}
    for e in self.catalog:
      repos.setdefault(e.app_id, []).append(e.repo)
    return {app_id: names for app_id, names in repos.items() if len(names) > 1}


def no_bundle_message(app_id: AppID) -> str:
  return f"No bundle found for {app_id}; run `kelso load <path>` on its bundle"


def _ids(names) -> list[AppID]:
  ids = []
  for name in names:
    try:
      ids.append(AppID(name))
    except ValueError:
      continue
  return ids


def build_inventory(ctx: "KelsoCtx") -> Inventory:
  run_root = ctx.config.run_root
  names = [p.name for p in run_root.iterdir()] if run_root.is_dir() else []
  loaded = frozenset(i for i in _ids(names) if ctx.loaded_paths(i).exists())

  origins = {i: ctx.loaded_origin(i) for i in _ids(ctx.config.app_config_ids())}

  catalog = []
  for name, repo in ctx.config.repos.items():
    entries = []
    for raw_id, rel_path in scan_bundles(repo.path):
      try:
        entries.append(CatalogEntry(AppID(raw_id), repo.path / rel_path, name))
      except ValueError:
        continue
    catalog += sorted(entries, key=lambda e: e.app_id)
  return Inventory(loaded, origins, tuple(catalog))
