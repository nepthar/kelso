"""What the commands that take several apps share."""

import logging
from collections.abc import Callable, Iterable, Mapping

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.updown import by_run_group, in_order
from kelso.lib.spec import AppSpec

logger = logging.getLogger("kelso.cli")


def resolve_apps(
  ctx: KelsoCtx,
  raws: Iterable[str],
  refuse: Callable[[AppID, KelsoCtx], object] | None = None,
) -> list[AppID]:
  """The apps the names stand for, each once.

  `refuse` raises for an app the command cannot act on; it sees every app
  before the caller touches the first.
  """
  apps = sorted({ctx.resolve_app_id(raw, prefer_loaded=True) for raw in raws})
  for app in apps if refuse else ():
    refuse(app, ctx)
  return apps


def each(
  ctx: KelsoCtx,
  apps: Iterable[AppID],
  act: Callable[[AppID], bool],
  *,
  reverse: bool = False,
  wait: float | None = None,
  specs: Mapping[AppID, AppSpec] | None = None,
) -> list[str]:
  """Run `act` on each app in run_group order, going on past a failure; the problems.

  One app alone fails as itself. `act`, `wait` and `specs` are `in_order`'s
  and `by_run_group`'s.
  """
  apps = list(apps)
  if len(apps) == 1:
    act(apps[0])
    return []
  groups = by_run_group(ctx, apps, specs)
  return in_order(groups, act, reverse=reverse, wait=wait, wait_last=False)


def finish(problems: list[str], apps: int) -> None:
  """End a command that went on past failed apps: exit 1 if any did."""
  if problems:
    logger.error("%d of %d apps failed: see above", len(problems), apps)
    raise SystemExit(1)
