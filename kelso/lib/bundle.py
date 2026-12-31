import os
import re
import shlex
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from kelso.lib.apps import AppID
from kelso.lib.spec import AppSpec

KLSO_SUFFIX = ".klso"
KLSO_MD_SUFFIX = ".klso.md"

KLSO_MD_CUTOFF_KB = 128

KLSO_MD_FILE_PATTERN = re.compile(r'^```(\w*)\s+klso_path="([^"]+?)(:\+x)?"\s*$')


def check_bundle_links(root: Path) -> None:
  root_resolved = root.resolve()

  def walk(folder: Path, ancestors: frozenset[Path]) -> None:
    try:
      entries = sorted(folder.iterdir())
    except OSError as e:
      raise ValueError(
        f"kelso cannot read {folder}: {e.strerror}. Make it readable, as with "
        f"`chmod u+rx {shlex.quote(str(folder))}`, or remove it from the bundle."
      ) from e
    for path in entries:
      if path.is_symlink():
        if not path.exists():
          raise ValueError(
            f"{path} is a link to {path.readlink()}, which is not there. "
            f"Remove it from the bundle, or point it at a file that is."
          )
        target = path.resolve()
        if not target.is_relative_to(root_resolved):
          raise ValueError(
            f"{path} links to {target}, outside the bundle. Remove the "
            "link, or copy what it points to into the bundle."
          )
        if target.is_dir():
          if target in ancestors:
            raise ValueError(
              f"{path} links to {target}, which loops back inside the bundle. "
              "Remove the link."
            )
          walk(path, ancestors | {target})
      elif path.is_dir():
        walk(path, ancestors | {path.resolve()})

  walk(root, frozenset({root_resolved}))


@dataclass
class BundleFolder:
  path: Path
  app_id: AppID

  def app_spec(self) -> AppSpec:
    return AppSpec.from_file(self.path / "manifest.toml", self.app_id)

  def extract_to(self, target: Path):
    check_bundle_links(self.path)
    target.mkdir(parents=True, exist_ok=True)
    shutil.copytree(self.path, target, dirs_exist_ok=True)
    # uv can install kelso's own apps owner-only, and a build container reads
    # the copy as another user.
    for path in [target, *target.rglob("*")]:
      mode = path.stat().st_mode
      path.chmod(mode | 0o044 | (0o011 if mode & 0o100 else 0))


@dataclass(frozen=True)
class MdFile:
  path: str
  executable: bool
  content: str

  @property
  def file_text(self) -> str:
    return self.content + "\n"


@dataclass(frozen=True)
class MdFileList:
  files: list[MdFile]
  unclosed_block: bool


@dataclass
class BundleMdFile:
  path: Path
  app_id: AppID
  files: list[MdFile]

  def app_spec(self) -> AppSpec:
    manifest = next(f for f in self.files if f.path == "manifest.toml")
    return AppSpec.from_bytes(manifest.content.encode(), self.app_id, self.path)

  def extract_to(self, target: Path):
    target.mkdir(parents=True, exist_ok=True)
    for md_file in self.files:
      dest = target / md_file.path
      dest.parent.mkdir(parents=True, exist_ok=True)
      dest.write_text(md_file.file_text)
      if md_file.executable:
        dest.chmod(dest.stat().st_mode | 0o111)


KelsoApp = BundleFolder | BundleMdFile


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


def scan_bundles(path: Path) -> Iterator[tuple[AppID, Path]]:
  if not path.is_dir():
    return
  for entry in sorted(path.iterdir()):
    if not entry.name.endswith((KLSO_SUFFIX, KLSO_MD_SUFFIX)):
      continue
    try:
      app = app_id_from_path(entry)
    except ValueError:
      continue
    yield app, entry.relative_to(path)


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
        return md_file.file_text
  return ""


def bundle_text(path: Path) -> str:
  if path.name.endswith(KLSO_MD_SUFFIX):
    try:
      return path.read_text()
    except OSError:
      return ""
  return manifest_text(path)


def load_bundle(path: Path) -> KelsoApp:
  app = app_id_from_path(path)
  if path.name.endswith(KLSO_MD_SUFFIX):
    return BundleMdFile(path, app, md_bundle_files(path.name, path.read_text()))
  return BundleFolder(path, app)


def extract_md_files(content: str) -> MdFileList:
  files = []
  unclosed = False
  lines = iter(content.splitlines())
  for line in lines:
    if not (match := KLSO_MD_FILE_PATTERN.match(line)):
      continue
    block = []
    for text in lines:
      if text.strip() == "```":
        break
      block.append(text)
    else:
      unclosed = True
    files.append(MdFile(match[2], bool(match[3]), "\n".join(block)))
  return MdFileList(files, unclosed)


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
