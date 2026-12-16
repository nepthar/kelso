import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from kelso.lib.bundle import (
  KLSO_MD_SUFFIX,
  BundleMdFile,
  KelsoApp,
  app_id_from_path,
  check_bundle_links,
  load_bundle,
)
from kelso.lib.run_layout import build_context
from kelso.lib.spec import AppRunUnit, AppSpec


@dataclass(frozen=True)
class Finding:
  subject: str
  message: str


@dataclass(frozen=True)
class BundleReport:
  problems: tuple[Finding, ...]
  warnings: tuple[Finding, ...]


SKIPPED_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__"})
MAX_SOURCE_BYTES = 256 * 1024

_LOOPBACK = r"(?:127\.0\.0\.1|localhost)"
_BINDS_LOOPBACK = re.compile(
  rf"(?<![a-z])(?:host|bind|listen|addr(?:ess)?)\w*\W{{1,4}}{_LOOPBACK}\b"
  rf"|\(\s*[\"']{_LOOPBACK}[\"']\s*,\s*(?:\d|\w*port)",
  re.IGNORECASE,
)


class _Files:
  def __init__(self, bundle: KelsoApp):
    self._root = bundle.path
    self._md = (
      {f.path: f for f in bundle._files} if isinstance(bundle, BundleMdFile) else None
    )

  def exists(self, rel: str) -> bool:
    if self._md is None:
      return (self._root / rel).exists()
    return rel in self._md or any(path.startswith(f"{rel}/") for path in self._md)

  def executable(self, rel: str) -> bool:
    if self._md is None:
      return os.access(self._root / rel, os.X_OK)
    return self._md[rel].executable

  def is_file(self, rel: str) -> bool:
    if self._md is None:
      return (self._root / rel).is_file()
    return rel in self._md

  def make_executable(self, rel: str) -> str:
    if self._md is None:
      return f"Run `chmod +x {self._root / rel}`."
    return f'Write its block as klso_path="{rel}:+x".'

  def texts(self, rel: str) -> Iterator[tuple[str, str]]:
    if self._md is not None:
      for path, file in self._md.items():
        if path == rel or path.startswith(f"{rel}/"):
          yield path, file.content
      return
    start = self._root / rel
    paths = [start] if start.is_file() else sorted(start.rglob("*"))
    for path in paths:
      if SKIPPED_DIRS & set(path.relative_to(self._root).parts):
        continue
      if not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
        continue
      try:
        yield str(path.relative_to(self._root)), path.read_text()
      except UnicodeDecodeError:
        continue


def check_bundle(path: Path) -> BundleReport:
  try:
    app = app_id_from_path(path)
    bundle = load_bundle(path)
    spec = bundle.app_spec()
  except ValueError as e:
    return BundleReport((Finding("", str(e)),), ())
  files = _Files(bundle)

  problems = []
  if path.is_dir():
    try:
      check_bundle_links(path)
    except ValueError as e:
      problems.append(Finding("", str(e)))
  for name, volume in spec.volumes.items():
    src = volume.src or name
    if volume.kind == "app" and not files.exists(src):
      what = "file block" if path.name.endswith(KLSO_MD_SUFFIX) else "file or folder"
      problems.append(
        Finding(
          f"[volumes.{name}]",
          f"names {src}, which is not in {app}'s bundle. Add that {what}, or "
          f"fix the volume's src.",
        )
      )

  warnings = []
  for unit_name, unit in spec.run_units.items():
    subject = f"[run.{unit_name}]"
    problems += [Finding(subject, m) for m in _start_problems(unit, files)]
    problems += [Finding(subject, m) for m in _build_problems(unit, path, files)]
    warnings += [Finding(subject, m) for m in _image_warnings(unit)]
    warnings += [Finding(subject, m) for m in _serving_warnings(unit, spec, files)]
  return BundleReport(tuple(problems), tuple(warnings))


def _in_bundle(unit: AppRunUnit, guest: str, files: _Files) -> str | None:
  for bound in unit.volumes.values():
    if bound.volume.kind != "app":
      continue
    src = bound.volume.src or bound.volume.name
    try:
      inside = PurePosixPath(guest).relative_to(bound.guest_path)
    except ValueError:
      continue
    return str(PurePosixPath(src) / inside)
  return None


def _start_problems(unit: AppRunUnit, files: _Files) -> list[str]:
  if not unit.command or not unit.command[0].startswith("/"):
    return []
  script = unit.command[0]
  rel = _in_bundle(unit, script, files)
  if rel is None or not files.exists(rel.split("/")[0]):
    return []
  if not files.is_file(rel):
    return [
      f"cmd starts {script}, which would be {rel} in the bundle, and that file "
      f"is not there. Add it, or fix cmd."
    ]
  if not files.executable(rel):
    return [
      f"cmd starts {script}, and {rel} is not executable, so the container "
      f"cannot run it. {files.make_executable(rel)}"
    ]
  return []


def _build_problems(unit: AppRunUnit, bundle: Path, files: _Files) -> list[str]:
  if unit.build is None:
    return []
  if bundle.is_dir():
    try:
      build_context(bundle, unit.build)
    except ValueError as e:
      return [str(e)]
    return []
  dockerfile = str(PurePosixPath(unit.build) / "Dockerfile")
  if files.is_file(dockerfile):
    return []
  return [
    f"build: {unit.build} has no Dockerfile. Add a file block for {dockerfile}, "
    "or fix build."
  ]


def _image_warnings(unit: AppRunUnit) -> list[str]:
  image = unit.image
  if image is None or "@" in image:
    return []
  tag = image.rsplit("/", 1)[-1].partition(":")[2]
  if tag and tag != "latest":
    return []
  return [
    f"image {image} names no version, so each host runs whatever build it "
    f"happened to pull. Pin one, as in `{image.partition(':')[0]}:1.2.3`."
  ]


def _serving_warnings(unit: AppRunUnit, spec: AppSpec, files: _Files) -> list[str]:
  if not unit.routes:
    return []
  sources = [
    (path, text)
    for bound in unit.volumes.values()
    if bound.volume.kind == "app"
    and files.exists(src := bound.volume.src or bound.volume.name)
    for path, text in files.texts(src)
  ]
  if not sources:
    return []

  notes = []
  for path, text in sources:
    for number, line in enumerate(text.splitlines(), 1):
      if _BINDS_LOOPBACK.search(line):
        notes.append(
          f"{path}:{number} looks like a server listening on loopback "
          f"(`{line.strip()[:80]}`). A route reaches a container from outside "
          f"it, so the server has to listen on 0.0.0.0."
        )
        break

  said = "\n".join(
    [
      *(text for _, text in sources),
      *(unit.command or ()),
      *unit.environment.values(),
      *(unit.healthcheck or ()),
    ]
  )
  for name, route in unit.routes.items():
    if not re.search(rf"(?<!\d){route.container_port}(?!\d)", said):
      notes.append(
        f"route {name} is on port {route.container_port}, which nothing in "
        f"the unit's files, cmd, env or healthcheck mentions. If the server "
        f"listens on another port, the route reaches nothing: make them match."
      )
  return notes
