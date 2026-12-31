from collections.abc import Callable
from dataclasses import dataclass

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest_diff import compare_manifests
from kelso.lib.observations import (
  DEGRADED,
  DOWN,
  FAILED,
  AppObservation,
  finished_one_shots,
)
from kelso.lib.options import APPS, DEFAULT_RUN_GROUP, SERVICE_RUN_GROUPS, SERVICES
from kelso.lib.run_layout import AppRunData, load_run_data, run_group
from kelso.lib.spec import AppSpec


@dataclass(frozen=True)
class AppFacts:
  observation: AppObservation
  spec: AppSpec | None
  manifest_error: str | None
  run_group: str
  status: str
  needs_config: bool
  needs_reload: bool
  dev: bool
  run_data: AppRunData | None

  @property
  def configured(self) -> str | None:
    if self.manifest_error:
      return "broken manifest"
    if self.spec and self.observation.config_exists:
      return "missing" if self.needs_config else "ready"
    return None

  @property
  def container_total(self) -> int:
    containers = self.observation.containers
    done = finished_one_shots(containers, self.spec.one_shots if self.spec else ())
    return len(containers) - len(done)

  @property
  def service(self) -> bool:
    return self.run_group in SERVICE_RUN_GROUPS

  @property
  def running(self) -> bool:
    return bool(self.observation.running_count)

  @property
  def failed(self) -> bool:
    return self.observation.failure is not None or self.status in (DEGRADED, FAILED)

  @property
  def exited(self) -> bool:
    # Kelso removes the containers it stops, so these exited outside it.
    return self.status == DOWN and bool(self.observation.containers)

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
      or self.exited
      or self.updateable
      or self.needs_config
      or self.needs_restart
      or self.needs_reload
    )


def app_facts(observation: AppObservation, ctx: KelsoCtx) -> AppFacts:
  app = observation.app_id
  error = None
  try:
    spec = ctx.loaded_spec(app)
  except ValueError as e:
    spec, error = None, str(e)
  # Never for an app with no store: reading one creates it.
  run_data = (
    load_run_data(spec, ctx) if spec is not None and observation.config_exists else None
  )
  return AppFacts(
    observation=observation,
    spec=spec,
    manifest_error=error,
    run_group=(run_data.config_values["run_group"].value or DEFAULT_RUN_GROUP)
    if run_data
    else run_group(ctx, spec),
    status=observation.status(*((spec.run_units, spec.one_shots) if spec else ())),
    needs_config=spec is None or bool(run_data and run_data.start_blockers),
    needs_reload=bool(
      spec
      and observation.source_spec
      and compare_manifests(spec.manifest, observation.source_spec.manifest)
    ),
    dev=run_data.dev_source is not None
    if run_data
    else ctx.dev_source(app) is not None,
    run_data=run_data,
  )


Filter = Callable[[AppFacts], bool]

# kelso-ui's tabs are the first six.
FILTERS: dict[str, tuple[str, Filter]] = {
  "all": ("every loaded app", lambda a: True),
  APPS: (f"run_group {DEFAULT_RUN_GROUP}", lambda a: not a.service),
  SERVICES: (f"run_group {' or '.join(SERVICE_RUN_GROUPS)}", lambda a: a.service),
  "running": ("something of it is running", lambda a: a.running),
  "stopped": (
    "stopped with `kelso stop`, or by a failed update: `kelso up` leaves it",
    lambda a: not a.running and a.observation.stopped,
  ),
  "attention": (
    "any of: failed, exited, updateable, needs_config, needs_restart, needs_reload",
    lambda a: a.attention,
  ),
  "down": (
    "not running, and not stopped: `kelso up` starts it",
    lambda a: not a.running and not a.observation.stopped,
  ),
  "failed": (
    "its last start or update failed, a unit exited with an error, or it is "
    "unhealthy or partly down",
    lambda a: a.failed,
  ),
  "exited": (
    "down, its units having exited cleanly outside kelso, as at a reboot",
    lambda a: a.exited,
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
  return [name for name, (_, test) in FILTERS.items() if test(facts)]


def listed(ctx: KelsoCtx, name: str) -> list[AppID]:
  test = FILTERS[name][1]
  return sorted(
    o.app_id for o in ctx.observations() if o.loaded and test(app_facts(o, ctx))
  )
