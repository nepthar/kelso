import time
from collections.abc import Callable, Iterable, Mapping
from logging import getLogger

from kelso.lib.apps import AppID
from kelso.lib.docker import KelsoRunUnitStatus, load_kelso_run_unit_status
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.run import start, stop
from kelso.lib.options import (
  ALWAYS,
  APP_RUN_GROUPS,
  APPS,
  RUN_GROUPS,
  SERVICE_RUN_GROUPS,
  SERVICES,
)
from kelso.lib.run_layout import load_run_data, run_group
from kelso.lib.spec import AppSpec
from kelso.lib.store import STOPPED_BY_OPERATOR

logger = getLogger("kelso.lifecycle.updown")

DEFAULT_WAIT = 60
SETTLE = 10

RunGroups = list[tuple[str, list[AppID]]]
# What `up` and `down` move; run_group always is kelsod's.
_SERVICES = tuple(group for group in SERVICE_RUN_GROUPS if group != ALWAYS)


def by_run_group(
  ctx: KelsoCtx, apps: Iterable[AppID], specs: Mapping[AppID, AppSpec] | None = None
) -> RunGroups:
  """The apps under their run_group, in the order the groups start.

  `specs` holds the manifest of each app that is not loaded yet.
  """
  groups: dict[str, list[AppID]] = {}
  for app in sorted(set(apps)):
    spec = (specs or {}).get(app) or ctx.readable_spec(app)
    groups.setdefault(run_group(app, ctx, spec), []).append(app)
  return [(name, groups[name]) for name in RUN_GROUPS if name in groups]


def in_order(
  groups: RunGroups,
  act: Callable[[AppID], bool],
  *,
  reverse: bool = False,
  wait: float | None = None,
  wait_last: bool = True,
  verb: str = "",
) -> list[str]:
  """Run `act` on each app, a run_group at a time, past any failure; the problems.

  `act` says whether the app should now be coming up. With `wait`, those of a
  group get that long to be ready before the next begins (and the last group
  too, with `wait_last`); one that is not ready is a problem.
  """
  problems: list[str] = []
  ordered = groups[::-1] if reverse else groups
  for index, (name, members) in enumerate(ordered):
    if verb:
      logger.info("%s run_group %s", verb, name)
    coming_up = []
    for app in members:
      try:
        if act(app):
          coming_up.append(app)
      except (ValueError, RuntimeError) as error:
        problems.append(f"{app}: {error}")
        logger.error("%s: %s", app, error)
      except Exception as error:
        # Whatever went wrong with one app, the rest still get their turn.
        problems.append(f"{app}: {error}")
        logger.exception("%s: failed", app)
    if coming_up and wait is not None and (wait_last or index < len(ordered) - 1):
      for app in wait_ready(coming_up, wait):
        problems.append(f"{app}: not ready after {wait:g}s")
        logger.error("%s: not ready after %gs", app, wait)
  return problems


def check_which(which: str) -> None:
  if which not in (SERVICES, APPS):
    raise ValueError(f"{which!r} is not one of {SERVICES}, {APPS}")


def _loaded(ctx: KelsoCtx, run_groups: tuple[str, ...]) -> RunGroups:
  loaded = [AppID(app) for app in ctx.inventory.loaded]
  return [(n, m) for n, m in by_run_group(ctx, loaded) if n in run_groups]


def up(ctx: KelsoCtx, which: str = APPS, *, wait: float = DEFAULT_WAIT) -> list[str]:
  """Start the services, and with "apps" the apps too, by run_group; the problems."""
  check_which(which)
  for _, members in _loaded(ctx, (ALWAYS,)):
    for app in members:
      if not ctx.run_state(app).running_count:
        logger.info(
          "%s is in run_group always, which `kelso up` leaves alone; start it "
          "with `kelso start %s`",
          app,
          app,
        )
  return _up(ctx, _SERVICES + (APP_RUN_GROUPS if which == APPS else ()), wait)


def down(ctx: KelsoCtx, which: str = SERVICES) -> list[str]:
  """Stop the apps, and with "services" those too, in reverse; the problems."""
  check_which(which)
  return _down(ctx, APP_RUN_GROUPS + (_SERVICES if which == SERVICES else ()))


def start_always(ctx: KelsoCtx) -> list[str]:
  return _up(ctx, (ALWAYS,), None)


def stop_always(ctx: KelsoCtx) -> list[str]:
  return _down(ctx, (ALWAYS,))


def _up(ctx: KelsoCtx, run_groups: tuple[str, ...], wait: float | None) -> list[str]:
  stopped: list[AppID] = []
  blocked: list[AppID] = []

  def act(app: AppID) -> bool:
    store = ctx.existing_app_store(app)
    if store is not None and store.get_meta(STOPPED_BY_OPERATOR):
      stopped.append(app)
      return False
    with ctx.locked(f"up {app}", app):
      # docker leaves a unit it stopped cleanly at shutdown down, so some
      # units running does not mean the app is.
      units = ctx.run_state(app).containers
      if units and all(unit.state.lower() == "running" for unit in units):
        logger.info("  %s: already running", app)
        return True
      if load_run_data(ctx.require_loaded_spec(app), ctx).start_blockers:
        blocked.append(app)
        return False
      start(app, ctx)
      logger.info("  %s: started", app)
      return True

  problems = in_order(_loaded(ctx, run_groups), act, wait=wait, verb="Starting")
  if stopped:
    logger.info(
      "Skipped %d stopped app%s: %s. An app stopped with `kelso stop` stays "
      "stopped until you start it with `kelso start <app>`.",
      len(stopped),
      "" if len(stopped) == 1 else "s",
      ", ".join(stopped),
    )
  if blocked:
    logger.info(
      "Skipped %d app%s that cannot start yet: %s. `kelso start <app>` says "
      "what each is missing.",
      len(blocked),
      "" if len(blocked) == 1 else "s",
      ", ".join(blocked),
    )
  return problems


def _down(ctx: KelsoCtx, run_groups: tuple[str, ...]) -> list[str]:
  def act(app: AppID) -> bool:
    with ctx.locked(f"down {app}", app):
      stop(app, ctx, action="down")
    logger.info("  %s: stopped", app)
    return False

  units = load_kelso_run_unit_status()
  groups = [
    (name, running)
    for name, members in _loaded(ctx, run_groups)
    if (running := [a for a in members if _running(units.get(a, ()))])
  ]
  return in_order(groups, act, reverse=True, verb="Stopping")


def _running(units: tuple[KelsoRunUnitStatus, ...]) -> bool:
  return any(unit.state.lower() == "running" for unit in units)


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
