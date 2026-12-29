import subprocess
from collections.abc import Iterable
from logging import getLogger
from pathlib import Path
from typing import IO

from kelso.lib.docker import DOCKER

logger = getLogger("kelso.lifecycle.rootfs")

ROOTFS_IMAGE = "alpine:3.22"


def run_as_root(
  what: str,
  script: str,
  mounts: Iterable[Path],
  *,
  stdout: IO[bytes] | None = None,
) -> None:
  # dict, not set: docker rejects a path bound twice, and tests need a stable order.
  resolved = dict.fromkeys(str(mount.resolve()) for mount in mounts)

  # `-v host:guest` is colon-delimited, so a colon in a path silently becomes
  # a different bind rather than an error. Kelso does not allow one anywhere
  # it puts files, so refuse here rather than mount something unintended.
  for path in resolved:
    if ":" in path:
      raise ValueError(
        f"Kelso cannot use a path containing a colon: {path}\n"
        f"Rename it, or point the matching root in config.toml somewhere else."
      )
  binds = [arg for path in resolved for arg in ("-v", f"{path}:{path}")]

  cmd = [DOCKER, "run", "--rm", *binds, ROOTFS_IMAGE, "sh", "-c", script]

  logger.debug("using a throwaway %s container to %s", ROOTFS_IMAGE, what)
  logger.debug("running as root in a container: %s", " ".join(cmd))
  result = subprocess.run(cmd, stdout=stdout, stderr=subprocess.PIPE)

  if result.returncode != 0:
    detail = (result.stderr or b"").decode(errors="replace").strip()
    message = (
      f"Unable to {what}. Kelso does this in a throwaway {ROOTFS_IMAGE} "
      f"container because containers write volume files as root; that "
      f"container exited {result.returncode}. "
      f"Check the daemon with `docker info`."
    )
    raise RuntimeError(f"{message}\n{detail}" if detail else message)


def show_to_docker(root: Path, paths: Iterable[Path]) -> None:
  # For `docker_in_vm`: Docker Desktop's VM trusts a name it has looked up for
  # an hour. A folder deleted and made again on the host cannot be bound until
  # the VM looks at it again: "bind source path does not exist".
  targets = [str(path.resolve()) for path in paths]
  if not targets:
    return
  mount = str(root.resolve())
  cmd = [DOCKER, "run", "--rm", "-v", f"{mount}:{mount}:ro", ROOTFS_IMAGE]
  logger.debug("showing docker %s", ", ".join(targets))
  subprocess.run([*cmd, "stat", "--", *targets], capture_output=True)
