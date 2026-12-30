import shlex
from logging import getLogger
from pathlib import Path

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import RunState
from kelso.lib.rootfs import run_as_root

logger = getLogger("kelso.operations")


def container_recovery_message(state: RunState) -> str:
  ids = ", ".join(
    container.container_id or container.name for container in state.containers
  )
  return (
    f"App {state.app_id} has Kelso-labeled containers but no usable compose.yml: {ids}. "
    "Refusing to remove state; recover or remove these containers manually."
  )


def require_stopped(app: AppID, ctx: KelsoCtx) -> None:
  running_count = ctx.run_state(app).running_count
  if running_count:
    raise ValueError(
      f"App {app} has {running_count} running Kelso-labeled container(s); "
      f"run `kelso stop {app}` first"
    )


def remove_as_root(path: Path) -> bool:
  if not path.exists():
    return False
  run_as_root(
    f"remove {path}", f"rm -rf -- {shlex.quote(str(path.resolve()))}", [path.parent]
  )
  return True
