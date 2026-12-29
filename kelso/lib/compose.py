import io
import logging
import re
from pathlib import Path

from kelso.lib.apps import AppID
from kelso.lib.docker import (
  docker_run_command,
  sink_output,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import (
  load_run_data,
)
from kelso.lib.spec import AppSpec
from kelso.lib.util import strip_terminal_codes

logger = logging.getLogger("kelso.compose")


def compose_env(app_id: AppID, ctx: KelsoCtx) -> dict[str, str]:
  paths = ctx.loaded_paths(app_id)
  env = blank_env(paths.run_path)
  try:
    spec = AppSpec.from_file(paths.manifest_path, app_id)
    env.update(load_run_data(spec, ctx).config_env())
  except ValueError as e:
    logger.debug("no config env for %s: %s", app_id, e)
  return env


# `$$` is compose's literal dollar, so pairs are consumed left to right.
_PLACEHOLDER = re.compile(r"\$(?:\$|\{?([A-Za-z_][A-Za-z0-9_]*))")


def blank_env(run_path: Path) -> dict[str, str]:
  try:
    text = (run_path / "compose.yml").read_text()
  except FileNotFoundError:
    return {}
  return dict.fromkeys(filter(None, _PLACEHOLDER.findall(text)), "")


def logs(app_id: AppID, extra_args: list[str], ctx: KelsoCtx) -> None:
  state = ctx.run_state(app_id)
  if not state.compose_exists:
    raise ValueError(f"App {app_id} is not loaded; run `kelso load {app_id}` first")

  docker_run_command(
    ["compose", "logs", *(extra_args or [])],
    cwd=state.run_path,
    json_output=False,
    check=True,
    env=compose_env(app_id, ctx),
  )


def logs_text(app_id: AppID, ctx: KelsoCtx, *, tail: int) -> str:
  state = ctx.run_state(app_id)
  if not state.compose_exists:
    raise ValueError(f"App {app_id} is not loaded; run `kelso load {app_id}` first")

  captured = io.StringIO()
  with sink_output(captured):
    docker_run_command(
      ["compose", "logs", "--no-color", "--timestamps", "--tail", str(tail)],
      cwd=state.run_path,
      json_output=False,
      check=False,
      env=compose_env(app_id, ctx),
    )
  # `--no-color` covers compose's own prefixes, not what a container printed.
  return in_time_order(strip_terminal_codes(captured.getvalue()))


_LOG_LINE = re.compile(r"(?P<unit>\S+\s+\| )(?P<at>\d{4}-\d\d-\d\dT\S+Z) ?")


# Compose prints containers' lines one after another, in an order that varies.
def in_time_order(text: str) -> str:
  lines = []
  for line in text.splitlines(keepends=True):
    found = _LOG_LINE.match(line)
    at = found["at"] if found else ""
    lines.append((at, found["unit"] + line[found.end() :] if found else line))
  return "".join(line for _, line in sorted(lines, key=lambda pair: pair[0]))
