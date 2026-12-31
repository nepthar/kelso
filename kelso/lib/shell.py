import os
import pwd
import re
from dataclasses import dataclass
from pathlib import Path

from kelso.lib.apps import AppID
from kelso.lib.compose import compose_env
from kelso.lib.kelso import KelsoCtx
from kelso.lib.spec import AppCommand

# docker cannot end an exec: killing the client leaves its shell running.
PID_MARKER = re.compile(rb"\x1b\]697;kelso-pid=(\d+)\x07")


@dataclass(frozen=True)
class ShellCommand:
  app_id: AppID
  unit: str
  unit_shell: tuple[str, ...]
  docker_args: list[str]
  cwd: Path
  env: dict[str, str]
  commands: tuple[AppCommand, ...]


def shell_command(
  app: str,
  unit: str,
  ctx: KelsoCtx,
  *,
  announce_pid: bool = False,
) -> ShellCommand:
  app_id = ctx.resolve_app_id(app, prefer_loaded=True)
  state = ctx.run_state(app_id)
  if not state.compose_exists:
    raise ValueError(f"App {app_id} is not loaded; run `kelso load {app_id}` first")
  spec = ctx.require_loaded_spec(app_id)
  running = sorted(
    c.run_unit
    for c in state.containers
    if c.state.lower() == "running" and c.run_unit in spec.run_units
  )
  if unit not in running:
    if running:
      raise ValueError(
        f"{unit} is not running in {app_id}; running units: {', '.join(running)}"
      )
    raise ValueError(f"{app_id} is not running; run `kelso start {app_id}` first")
  unit_shell = spec.run_units[unit].shell
  prompt = f"{app_id.stem}:{unit}"
  script = "command -v bash >/dev/null 2>&1 && exec bash || exec sh"
  if announce_pid:
    script = "printf '\\033]697;kelso-pid=%s\\007' $$; " + script
  # bash's rc files set PS1 after the environment does; PROMPT_COMMAND runs later.
  rc = f'PROMPT_COMMAND=PS1="{prompt} \\$ "; unset PROMPT_COMMAND'
  return ShellCommand(
    app_id=app_id,
    unit=unit,
    unit_shell=unit_shell,
    docker_args=[
      *("compose", "exec", "-e", f"PS1={prompt} $ ", "-e", rc),
      *(unit, *unit_shell, script),
    ],
    cwd=state.run_path,
    env=compose_env(app_id, ctx),
    commands=tuple(c for _, c in sorted(spec.commands.items()) if c.run_unit == unit),
  )


def hangup_args(cmd: ShellCommand, pid: int) -> list[str]:
  return ["compose", "exec", "-T", cmd.unit, *cmd.unit_shell, f"kill -HUP {pid}"]


def host_shell() -> tuple[list[str], Path]:
  user = pwd.getpwuid(os.getuid())
  return [user.pw_shell or "/bin/sh", "-l"], Path(user.pw_dir)
