"""The filters `kelso list` offers, and what each asks of a loaded app."""

from collections.abc import Callable
from dataclasses import dataclass

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import DEGRADED, STOPPED, AppObservation
from kelso.lib.options import APP_RUN_GROUPS, APPS, SERVICE_RUN_GROUPS, SERVICES
from kelso.lib.run_layout import AppRunData, load_run_data, run_group
from kelso.lib.spec import AppSpec


@dataclass(frozen=True)
class AppFacts:
  """What the filters ask about one loaded app, worked out once."""

  observation: AppObservation
  run_group: str
  # ok, healthy, degraded, finished, or stopped for anything not running.
  status: str
  needs_config: bool
  needs_reload: bool
  dev: bool
  # None when the manifest no longer parses, or the app has no stored config.
  run_data: AppRunData | None

  @property
  def service(self) -> bool:
    return self.run_group in SERVICE_RUN_GROUPS

  @property
  def running(self) -> bool:
    return bool(self.observation.running_count)

  @property
  def failed(self) -> bool:
    return (
      self.observation.start_failed
      or self.status == DEGRADED
      or self.observation.crashed
    )

  @property
  def shown_status(self) -> str:
    """`status`, with not running told apart: failed, stopped, or down."""
    if self.status != STOPPED:
      return self.status
    if self.failed:
      return "failed"
    return STOPPED if self.observation.stopped else "down"

  @property
  def updateable(self) -> bool:
    return bool(self.observation.update_version or self.observation.newer_images)

  @property
  def needs_restart(self) -> bool:
    return bool(self.observation.changes_pending and self.running)

  @property
  def attention(self) -> bool:
    return (
      self.failed
      or self.updateable
      or self.needs_config
      or self.needs_restart
      or self.needs_reload
    )


def app_facts(
  observation: AppObservation, ctx: KelsoCtx, spec: AppSpec | None
) -> AppFacts:
  """`spec` is the app's loaded spec, or None when its manifest no longer parses."""
  app = observation.app_id
  # Never for an app with no store: reading one creates it.
  run_data = (
    load_run_data(spec, ctx) if spec is not None and observation.config_exists else None
  )
  return AppFacts(
    observation=observation,
    run_group=run_group(app, ctx, spec),
    status=observation.status(*((spec.run_units, spec.one_shots) if spec else ())),
    # A manifest that no longer parses needs fixing before anything else.
    needs_config=spec is None or bool(run_data and run_data.start_blockers),
    needs_reload=ctx.manifest_stale(app),
    dev=ctx.dev_source(app) is not None,
    run_data=run_data,
  )


def _named(run_groups: tuple[str, ...]) -> str:
  return f"run_group {', '.join(run_groups[:-1])} or {run_groups[-1]}"


Filter = Callable[[AppFacts], bool]

# `kelso list` takes these; kelso-ui's tabs are the first six.
FILTERS: dict[str, tuple[str, Filter]] = {
  "all": ("every loaded app", lambda a: True),
  APPS: (_named(APP_RUN_GROUPS), lambda a: not a.service),
  SERVICES: (_named(SERVICE_RUN_GROUPS), lambda a: a.service),
  "running": ("something of it is running", lambda a: a.running),
  "stopped": ("stopped with `kelso stop`", lambda a: a.observation.stopped),
  "attention": (
    "any of: failed, updateable, needs_config, needs_restart, needs_reload",
    lambda a: a.attention,
  ),
  "down": (
    "not running, and not stopped: `kelso up` starts it",
    lambda a: not a.running and not a.observation.stopped,
  ),
  "failed": (
    "its last start failed, it went down by itself, or it is unhealthy or partly down",
    lambda a: a.failed,
  ),
  "updateable": ("a new version or image is available", lambda a: a.updateable),
  "needs_config": ("cannot start until config is set", lambda a: a.needs_config),
  "needs_restart": (
    "running, with config changed since it started",
    lambda a: a.needs_restart,
  ),
  "needs_reload": (
    "its manifest changed where it was loaded from",
    lambda a: a.needs_reload,
  ),
  "network": ("run_group network", lambda a: a.run_group == "network"),
  "dev": ("loaded as a dev app", lambda a: a.dev),
}


def lists_of(facts: AppFacts) -> list[str]:
  """Every `kelso list` filter the app is in."""
  return [name for name, (_, test) in FILTERS.items() if test(facts)]


def listed(ctx: KelsoCtx, name: str) -> list[AppID]:
  """The loaded apps `kelso list` prints for the filter `name`."""
  test = FILTERS[name][1]
  return sorted(
    o.app_id
    for o in ctx.observations()
    if o.loaded and test(app_facts(o, ctx, ctx.readable_spec(o.app_id)))
  )
