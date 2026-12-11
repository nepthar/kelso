import time
from collections.abc import Callable, Iterable
from logging import getLogger

from kelso.lib.apps import AppID, read_last_app_action
from kelso.lib.docker import KelsoRunUnitStatus, load_kelso_run_unit_status
from kelso.lib.groups import by_run_group
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.run import start, stop
from kelso.lib.options import ALWAYS, RUN_GROUPS

logger = getLogger("kelso.lifecycle.updown")

DEFAULT_WAIT = 60
SETTLE = 10
# What `down` records for each app, so `up` starts them again.
DOWN_ACTION = "down"

Tiers = list[tuple[str, list[AppID]]]


def _loaded(ctx: KelsoCtx) -> list[AppID]:
  return [AppID(app) for app in ctx.inventory.loaded]


def up(
  ctx: KelsoCtx,
  apps: Iterable[AppID] | None = None,
  *,
  wait: float = DEFAULT_WAIT,
  resume: bool = False,
  through: str = RUN_GROUPS[-1],
) -> list[str]:
  """Start `apps` (default: all loaded) by run_group, up to `through`; the problems."""
  tiers = by_run_group(ctx, _loaded(ctx) if apps is None else apps)
  last = RUN_GROUPS.index(through)
  for name, members in tiers:
    for app in members if name == ALWAYS else ():
      if not ctx.run_state(app).running_count:
        logger.info(
          "%s is in run_group always, which `kelso up` leaves alone; start it "
          "with `kelso start %s`",
          app,
          app,
        )
  tiers = [(n, m) for n, m in tiers if n != ALWAYS and RUN_GROUPS.index(n) <= last]
  return _up(ctx, tiers, wait, resume=resume)


def down(ctx: KelsoCtx, apps: Iterable[AppID] | None = None) -> list[str]:
  """Stop `apps` (default: all loaded) by run_group, last first; the problems."""
  tiers = by_run_group(ctx, _loaded(ctx) if apps is None else apps)
  return _down(ctx, [(n, m) for n, m in tiers if n != ALWAYS])


def _always(ctx: KelsoCtx) -> Tiers:
  return [(n, m) for n, m in by_run_group(ctx, _loaded(ctx)) if n == ALWAYS]


def start_always(ctx: KelsoCtx) -> list[str]:
  return _up(ctx, _always(ctx), None)


def stop_always(ctx: KelsoCtx) -> list[str]:
  return _down(ctx, _always(ctx))


def each(
  ctx: KelsoCtx,
  apps: Iterable[AppID],
  act: Callable[[AppID], None],
  *,
  reverse: bool = False,
  wait: float | None = None,
) -> list[str]:
  """Run `act` on each app by run_group, going on past a failure; the problems.

  With `wait`, a group's running apps are given that long to be ready before
  the next group begins.
  """
  apps = list(apps)
  tiers = by_run_group(ctx, apps)
  problems: list[str] = []
  for index, (_, members) in enumerate(reversed(tiers) if reverse else tiers):
    for app in members:
      try:
        act(app)
      except (ValueError, RuntimeError) as error:
        if len(apps) == 1:
          raise
        problems.append(f"{app}: {error}")
        logger.error("%s: %s", app, error)
    if wait is not None and index < len(tiers) - 1:
      running = [app for app in members if ctx.run_state(app).running_count]
      for app in wait_ready(running, wait):
        logger.warning("%s: not ready after %gs; going on", app, wait)
  return problems


def _up(
  ctx: KelsoCtx, tiers: Tiers, wait: float | None, *, resume: bool = False
) -> list[str]:
  problems: list[str] = []
  stopped: list[AppID] = []
  for name, apps in tiers:
    logger.info("Starting run_group %s", name)
    waiting = []
    for app in apps:
      last = read_last_app_action(app, ctx)
      if last == "stopped":
        stopped.append(app)
        continue
      if resume and last != "started":
        logger.info("  %s: not running before, left alone", app)
        continue
      try:
        with ctx.locked(f"up {app}", app):
          # docker leaves a unit it stopped cleanly at shutdown down, so some
          # units running does not mean the app is.
          units = ctx.run_state(app).containers
          if units and all(unit.state.lower() == "running" for unit in units):
            logger.info("  %s: already running", app)
          else:
            start(app, ctx)
            logger.info("  %s: started", app)
        waiting.append(app)
      except (ValueError, RuntimeError) as error:
        problems.append(f"{app}: {error}")
        logger.warning("  %s: failed: %s", app, error)
      except Exception as error:
        # Whatever went wrong with one app, the rest still start.
        problems.append(f"{app}: {error}")
        logger.exception("  %s: failed", app)
    for app in wait_ready(waiting, wait) if wait is not None else ():
      problems.append(f"{app}: not ready after {wait:g}s")
      logger.warning("  %s: not ready after %gs; going on", app, wait)
  if stopped:
    logger.info(
      "Skipped %d stopped app%s: %s. An app stopped with `kelso stop` stays "
      "stopped until you start it with `kelso start <app>`.",
      len(stopped),
      "" if len(stopped) == 1 else "s",
      ", ".join(stopped),
    )
  return problems


def _down(ctx: KelsoCtx, tiers: Tiers) -> list[str]:
  problems: list[str] = []
  for name, apps in reversed(tiers):
    running = [app for app in apps if ctx.run_state(app).running_count]
    if not running:
      continue
    logger.info("Stopping run_group %s", name)
    for app in running:
      try:
        with ctx.locked(f"down {app}", app):
          stop(app, ctx, action=DOWN_ACTION)
        logger.info("  %s: stopped", app)
      except (ValueError, RuntimeError) as error:
        problems.append(f"{app}: {error}")
        logger.warning("  %s: failed: %s", app, error)
      except Exception as error:
        problems.append(f"{app}: {error}")
        logger.exception("  %s: failed", app)
  return problems


def wait_ready(
  apps: list[AppID],
  wait: float = DEFAULT_WAIT,
  *,
  loader: Callable[[], dict[str, tuple[KelsoRunUnitStatus, ...]]] | None = None,
) -> list[AppID]:
  read = loader or load_kelso_run_unit_status
  began = time.monotonic()
  while True:
    settled = time.monotonic() - began >= SETTLE
    units = read()
    pending = [app for app in apps if not _ready(units.get(app, ()), settled)]
    if (
      not pending
      or time.monotonic() - began >= wait
      or all(any(u.health == "unhealthy" for u in units.get(a, ())) for a in pending)
    ):
      return pending
    time.sleep(1)


def ensure_ready(
  app: AppID,
  *,
  wait: float = DEFAULT_WAIT,
  backup: str | None = None,
  loader: Callable[[], dict[str, tuple[KelsoRunUnitStatus, ...]]] | None = None,
  logs_cmd: str | None = None,
) -> None:
  read = loader or load_kelso_run_unit_status
  if not wait_ready([app], wait, loader=read):
    return
  units = read().get(app, ())
  detail = (
    ", ".join(f"{u.run_unit}: {u.status or u.state}" for u in units)
    or "no containers running"
  )
  back = (
    f" To go back, run `kelso stop {app} && kelso restore {app} {backup}`."
    if backup
    else ""
  )
  logs_hint = logs_cmd or f"kelso logs {app}"
  raise RuntimeError(
    f"{app} did not become healthy ({detail}). Check `{logs_hint}`.{back}"
  )


def _ready(units: tuple[KelsoRunUnitStatus, ...], settled: bool) -> bool:
  return bool(units) and all(_unit_ready(unit, settled) for unit in units)


def _unit_ready(unit: KelsoRunUnitStatus, settled: bool) -> bool:
  if unit.state == "running":
    # With no healthcheck, still running once SETTLE has passed is the test.
    return unit.health == "healthy" or (unit.health == "" and settled)
  # A one-shot command that finished cleanly has done what it was started for.
  return unit.finished
