import io
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from typing import Any, TextIO

from kelso.lib.spec import KELSO_APP_ID_LABEL, KELSO_RUN_UNIT_LABEL

logger = getLogger("kelso.docker")

DOCKER = "docker"

_output_sink: ContextVar[TextIO | None] = ContextVar("docker_output_sink", default=None)

_ERROR_TAIL = 1500


@contextmanager
def sink_output(sink: TextIO) -> Iterator[None]:
  token = _output_sink.set(sink)
  try:
    yield
  finally:
    _output_sink.reset(token)


@dataclass(frozen=True)
class KelsoRunUnitStatus:
  app_id: str
  run_unit: str
  container_id: str
  name: str
  state: str
  status: str = ""

  @property
  def finished(self) -> bool:
    return self.state.lower() == "exited" and self.status.startswith("Exited (0)")

  @property
  def health(self) -> str:
    if "(health: starting)" in self.status:
      return "starting"
    if "(unhealthy)" in self.status:
      return "unhealthy"
    if "(healthy)" in self.status:
      return "healthy"
    return ""


@dataclass(frozen=True)
class DockerReturn:
  returncode: int
  data: list[dict[str, Any]]


def _parse_docker_label_string(raw: str) -> dict[str, str]:
  labels: dict[str, str] = {}
  for part in raw.split(","):
    key, sep, value = part.partition("=")
    if sep:
      labels[key] = value
  return labels


def load_unit_status(
  app_label: str, *, check: bool = False
) -> dict[str, tuple[KelsoRunUnitStatus, ...]]:
  result = docker_run_command(
    ["ps", "-a", "--filter", f"label={app_label}"],
    check=check,
  )

  statuses: dict[str, list[KelsoRunUnitStatus]] = {}
  for container in result.data:
    labels = _parse_docker_label_string(container.get("Labels") or "")
    app_id = labels.get(app_label)
    if not app_id:
      continue
    run_unit = labels.get(KELSO_RUN_UNIT_LABEL, "")

    app_units = statuses.setdefault(app_id, [])
    app_units.append(
      KelsoRunUnitStatus(
        app_id=app_id,
        run_unit=run_unit,
        container_id=container.get("ID", ""),
        name=container.get("Names", ""),
        state=container.get("State", ""),
        status=container.get("Status", ""),
      )
    )
  return {app_id: tuple(app_units) for app_id, app_units in statuses.items()}


def load_kelso_run_unit_status(
  *, check: bool = False
) -> dict[str, tuple[KelsoRunUnitStatus, ...]]:
  return load_unit_status(KELSO_APP_ID_LABEL, check=check)


def running_apps() -> set[str]:
  return {
    app
    for app, units in load_kelso_run_unit_status().items()
    if any(unit.state.lower() == "running" for unit in units)
  }


@dataclass(frozen=True)
class DockerImage:
  id: str
  refs: tuple[str, ...]
  size: int
  digests: tuple[str, ...] = ()


_SIZE_UNITS = {"B": 1, "kB": 10**3, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12}


def _size_bytes(human: str) -> int:
  number = human.rstrip("kKMGTB")
  return int(float(number or 0) * _SIZE_UNITS.get(human[len(number) :], 1))


def list_images() -> list[DockerImage]:
  refs: dict[str, list[str]] = {}
  digests: dict[str, list[str]] = {}
  sizes: dict[str, int] = {}
  for row in docker_run_command(["image", "ls", "--digests"]).data:
    image_id = row.get("ID", "")
    repo, tag, digest = (
      row.get("Repository", ""),
      row.get("Tag", ""),
      row.get("Digest", ""),
    )
    refs.setdefault(image_id, [])
    digests.setdefault(image_id, [])
    if "<none>" not in (repo, tag):
      ref = f"{repo}:{tag}"
      if ref not in refs[image_id]:
        refs[image_id].append(ref)
    if repo and repo != "<none>" and digest and digest != "<none>":
      dref = f"{repo}@{digest}"
      if dref not in digests[image_id]:
        digests[image_id].append(dref)
    sizes[image_id] = _size_bytes(row.get("Size", ""))
  return [DockerImage(i, tuple(refs[i]), sizes[i], tuple(digests[i])) for i in refs]


def container_images() -> set[str]:
  return {row.get("Image", "") for row in docker_run_command(["ps", "-a"]).data}


def remove_image(image: DockerImage) -> None:
  cmd = ["image", "rm", *(image.refs or (image.id,))]
  result = subprocess.run([DOCKER, *cmd], capture_output=True, text=True)
  if result.returncode != 0:
    raise DockerError(cmd, result.returncode, result.stderr)


_PULL_DIGEST = re.compile(r"^Digest:\s*(sha256:[0-9a-f]{64})\s*$", re.M)


class _TeeSink:
  def __init__(self, primary: TextIO | None) -> None:
    self._primary = primary
    self.captured = io.StringIO()

  def write(self, text: str) -> int:
    self.captured.write(text)
    if self._primary is not None:
      self._primary.write(text)
    else:
      sys.stdout.write(text)
    return len(text)

  def flush(self) -> None:
    if self._primary is not None:
      self._primary.flush()
    else:
      sys.stdout.flush()


def pull_image(image: str, *, platform: str | None = None) -> str | None:
  cmd = ["pull", *(["--platform", platform] if platform else ()), image]
  tee = _TeeSink(_output_sink.get())
  with sink_output(tee):
    docker_run_command(cmd, json_output=False)
  found = _PULL_DIGEST.search(tee.captured.getvalue())
  return found.group(1) if found else None


def local_repo_digests(image: str, *, platform: str | None = None) -> list[str]:
  cmd = [
    "image",
    "inspect",
    *(("--platform", platform) if platform else ()),
    "--format",
    "{{json .RepoDigests}}",
    image,
  ]
  result = subprocess.run([DOCKER, *cmd], capture_output=True, text=True)
  if result.returncode != 0:
    return []
  refs = json.loads(result.stdout or "null") or []
  return [str(ref) for ref in refs if isinstance(ref, str) and "@" in ref]


def image_id(image: str, *, platform: str | None = None) -> str | None:
  cmd = [
    "image",
    "inspect",
    *(("--platform", platform) if platform else ()),
    "--format",
    "{{.Id}}",
    image,
  ]
  result = subprocess.run([DOCKER, *cmd], capture_output=True, text=True)
  if result.returncode != 0:
    return None
  found = result.stdout.strip()
  return found or None


def container_image_id(container_id: str) -> str | None:
  cmd = ["inspect", "--format", "{{.Image}}", container_id]
  result = subprocess.run([DOCKER, *cmd], capture_output=True, text=True)
  if result.returncode != 0:
    return None
  found = result.stdout.strip()
  return found or None


def has_buildx() -> bool:
  result = subprocess.run([DOCKER, "buildx", "version"], capture_output=True)
  return result.returncode == 0


def registry_digest(image: str, timeout: float = 60) -> str:
  cmd = ["buildx", "imagetools", "inspect", "--format", "{{json .Manifest.Digest}}"]
  cmd.append(image)
  result = subprocess.run(
    [DOCKER, *cmd], capture_output=True, text=True, timeout=timeout
  )
  if result.returncode != 0:
    raise DockerError(cmd, result.returncode, result.stderr)
  return json.loads(result.stdout)


class DockerError(RuntimeError):
  def __init__(self, cmd: list[str], returncode: int, stderr: str = "") -> None:
    self.cmd = cmd
    self.returncode = returncode
    self.stderr = stderr
    detail = stderr.strip() or "see the docker output above"
    super().__init__(f"docker {' '.join(cmd)} failed ({returncode}): {detail}")


def _parse_json_output(stdout: str) -> list[dict[str, Any]]:
  text = stdout.strip()
  if not text:
    return []
  try:
    parsed = json.loads(text)
    return parsed if isinstance(parsed, list) else [parsed]
  except json.JSONDecodeError:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class DockerTimeout(RuntimeError):
  pass


def _timed_out(cmd: list[str], timeout: float | None) -> DockerTimeout:
  # Killing the client does not stop what `compose exec` started in the
  # container; that runs on until it finishes or the container stops.
  return DockerTimeout(
    f"docker {' '.join(cmd)} was still running after {timeout:g} seconds; "
    f"kelso stopped waiting for it"
  )


def docker_run_command(
  cmd: list[str],
  *,
  cwd: Path | None = None,
  json_output: bool = True,
  check: bool = True,
  env: dict[str, str] | None = None,
  timeout: float | None = None,
) -> DockerReturn:
  full = [DOCKER, *cmd]
  if json_output:
    full += ["--format", "json"]

  run_env = {**os.environ, **env} if env else None
  logger.debug("running: %s (cwd=%s)", " ".join(full), cwd)

  sink = _output_sink.get() if not json_output else None
  if sink is not None:
    proc = subprocess.Popen(
      full,
      cwd=cwd,
      stdout=subprocess.PIPE,
      stderr=subprocess.STDOUT,
      text=True,
      env=run_env,
    )
    stdout = proc.stdout
    assert stdout is not None
    timed_out = threading.Event()

    def stop() -> None:
      timed_out.set()
      proc.kill()

    timer = threading.Timer(timeout, stop) if timeout else None
    if timer is not None:
      timer.start()
    chunks: list[str] = []
    try:
      # By line: `read(n)` waits for n characters, holding back everything a
      # slow pull prints until enough has piled up.
      for line in iter(stdout.readline, ""):
        sink.write(line)
        sink.flush()
        chunks.append(line)
    finally:
      if timer is not None:
        timer.cancel()
      stdout.close()
      proc.wait()
    if timed_out.is_set():
      raise _timed_out(cmd, timeout)
    text = "".join(chunks)
    if check and proc.returncode != 0:
      raise DockerError(cmd, proc.returncode, text[-_ERROR_TAIL:])
    return DockerReturn(returncode=proc.returncode or 0, data=[])

  if not json_output:
    # Else a piped command prints its receipt after the compose output it introduces.
    sys.stdout.flush()
  try:
    result = subprocess.run(
      full,
      cwd=cwd,
      capture_output=json_output,
      text=True,
      env=run_env,
      timeout=timeout,
    )
  except subprocess.TimeoutExpired:
    raise _timed_out(cmd, timeout) from None

  if check and result.returncode != 0:
    raise DockerError(cmd, result.returncode, result.stderr if json_output else "")

  data = _parse_json_output(result.stdout) if json_output else []
  return DockerReturn(returncode=result.returncode, data=data)


def docker_output(
  cmd: list[str],
  *,
  cwd: Path,
  env: dict[str, str],
  timeout: float,
) -> str:
  try:
    result = subprocess.run(
      [DOCKER, *cmd],
      cwd=cwd,
      capture_output=True,
      text=True,
      env={**os.environ, **env},
      timeout=timeout,
    )
  except subprocess.TimeoutExpired:
    raise _timed_out(cmd, timeout) from None
  if result.returncode != 0:
    raise DockerError(cmd, result.returncode, result.stderr)
  return result.stdout


def server_major() -> int | None:
  try:
    data = docker_run_command(["version"]).data
  except (DockerError, OSError):
    return None
  server = data[0].get("Server") if data and isinstance(data[0], dict) else None
  found = re.match(r"(\d+)\.", (server or {}).get("Version", ""))
  return int(found[1]) if found else None


def image_exists(tag: str, *, platform: str | None = None) -> bool:
  cmd = [
    "image",
    "inspect",
    *(("--platform", platform) if platform else ()),
    tag,
  ]
  return docker_run_command(cmd, check=False).returncode == 0
