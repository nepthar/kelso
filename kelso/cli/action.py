import sys
from collections.abc import Collection

from kelso.action import Action
from kelso.lib.activity import BY_CLI
from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx


def cli_action(
  ctx: KelsoCtx, verb: str, *, app: AppID | Collection[AppID] | None = None
) -> Action:
  if app is not None and not isinstance(app, AppID):
    app = next(iter(app)) if len(app) == 1 else None
  return Action(
    ctx,
    verb,
    app=app,
    echo=sys.stderr,
    echo_logs=False,
    capture_docker=not sys.stderr.isatty(),
    started_by=BY_CLI,
  )
