import logging
from collections.abc import Callable, Iterable, Mapping

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.spec import AppSpec
from kelso.operations.updown import by_run_group, in_order

logger = logging.getLogger("kelso.cli")


def resolve_apps(
  ctx: KelsoCtx,
  raws: Iterable[str],
  refuse: Callable[[AppID, KelsoCtx], object] | None = None,
) -> list[AppID]:
  apps = sorted({ctx.resolve_app_id(raw, prefer_loaded=True) for raw in raws})
  if refuse is not None:
    for app in apps:
      refuse(app, ctx)
  return apps


def each(
  ctx: KelsoCtx,
  apps: Iterable[AppID],
  act: Callable[[AppID], bool],
  *,
  reverse: bool = False,
  wait: float | None = None,
  specs: Mapping[AppID, AppSpec] = {},
) -> list[str]:
  apps = list(apps)
  # One app alone raises; several go on past a failure and return the problems.
  if len(apps) == 1:
    act(apps[0])
    return []
  groups = by_run_group(ctx, apps, specs)
  return in_order(groups, act, reverse=reverse, wait=wait, wait_last=False)


def finish(problems: list[str], apps: int) -> None:
  if problems:
    logger.error("%d of %d apps failed: see above", len(problems), apps)
    raise SystemExit(1)
