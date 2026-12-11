"""Run groups in order, the levels `kelso up` and `down` move between, and the
filters `kelso list` offers."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import DEGRADED, STOPPED, AppObservation
from kelso.lib.options import DEFAULT_RUN_GROUP, RUN_GROUPS, SERVICE_RUN_GROUPS
from kelso.lib.run_layout import load_run_data
from kelso.lib.spec import AppSpec

# What `kelso up` and `kelso down` take, lowest first, with the run_groups each
# adds: the services, then the apps. `always` is in neither: it is kelsod's.
LEVELS: dict[str, tuple[str, ...]] = {
  "services": ("service", "network"),
  "apps": ("early_app", "app", "late_app"),
}


def run_group(app: AppID | str, ctx: KelsoCtx) -> str:
  value = ctx.app_option(app, "run_group")
  return value if value in RUN_GROUPS else DEFAULT_RUN_GROUP


def by_run_group(ctx: KelsoCtx, apps: Iterable[AppID]) -> list[tuple[str, list[AppID]]]:
  """The apps under their run_group, in the order the groups start."""
  groups: dict[str, list[AppID]] = {}
  for app in sorted(set(apps)):
    groups.setdefault(run_group(app, ctx), []).append(app)
  return [(name, groups[name]) for name in RUN_GROUPS if name in groups]


def check_level(level: str) -> None:
  if level not in LEVELS:
    raise ValueError(f"{level!r} is not one of {', '.join(LEVELS)}")


def up_to(level: str) -> tuple[str, ...]:
  """The run_groups `kelso up` starts: the services, and for "apps" the apps too."""
  names = list(LEVELS)
  return tuple(g for name in names[: names.index(level) + 1] for g in LEVELS[name])


def down_from(level: str) -> tuple[str, ...]:
  """The run_groups `kelso down` stops: the apps, and for "services" those too."""
  names = list(LEVELS)
  return tuple(g for name in names[names.index(level) :] for g in LEVELS[name])


def app_status(
  observation: AppObservation, ctx: KelsoCtx, spec: AppSpec | None = None
) -> str:
  if spec is None:
    try:
      spec = ctx.loaded_spec(observation.app_id)
    except ValueError:
      spec = None
  return observation.status(*((spec.run_units, spec.one_shots) if spec else ()))


@dataclass(frozen=True)
class AppFacts:
  """What the filters ask about one loaded app, worked out once."""

  observation: AppObservation
  run_group: str
  status: str
  needs_config: bool
  needs_reload: bool
  dev: bool

  @property
  def service(self) -> bool:
    return self.run_group in SERVICE_RUN_GROUPS

  @property
  def running(self) -> bool:
    return bool(self.observation.running_count)

  @property
  def failed(self) -> bool:
    return self.status == DEGRADED or (
      self.status == STOPPED
      and self.observation.last_action in ("started", "start-failed")
    )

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


_UNREAD = object()


def app_facts(
  observation: AppObservation, ctx: KelsoCtx, spec: AppSpec | None | object = _UNREAD
) -> AppFacts:
  """`spec` is the loaded spec if the caller has read it; None for a broken one."""
  app = observation.app_id
  if spec is _UNREAD:
    try:
      spec = ctx.loaded_spec(app)
    except ValueError:
      spec = None
  assert spec is None or isinstance(spec, AppSpec)
  return AppFacts(
    observation=observation,
    run_group=run_group(app, ctx),
    status=app_status(observation, ctx, spec),
    # A manifest that no longer parses needs fixing before anything else.
    needs_config=spec is None
    or (observation.config_exists and bool(load_run_data(spec, ctx).start_blockers)),
    needs_reload=ctx.manifest_stale(app),
    dev=ctx.dev_source(app) is not None,
  )


Filter = Callable[[AppFacts], bool]

# `kelso list` takes these; kelso-ui's tabs are the first six.
FILTERS: dict[str, tuple[str, Filter]] = {
  "all": ("every loaded app", lambda a: True),
  "apps": ("run_group early_app, app or late_app", lambda a: not a.service),
  "services": ("run_group always, service or network", lambda a: a.service),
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
  "failed": ("unhealthy, partly down, or exited on its own", lambda a: a.failed),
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
    o.app_id for o in ctx.observations() if o.loaded and test(app_facts(o, ctx))
  )


def resolve_apps(ctx: KelsoCtx, raws: Iterable[str]) -> list[AppID]:
  """The apps the names stand for, each once."""
  return sorted({ctx.resolve_app_id(raw, prefer_loaded=True) for raw in raws})
