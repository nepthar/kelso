"""The @groups a command takes in place of an app: computed sets of loaded apps."""

from collections.abc import Callable, Iterable

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import AppObservation
from kelso.lib.options import (
  DEFAULT_RUN_GROUP,
  RUN_GROUPS,
  SERVICE_RUN_GROUPS,
)

PREFIX = "@"


def run_group(app: AppID | str, ctx: KelsoCtx) -> str:
  value = ctx.app_option(app, "run_group")
  return value if value in RUN_GROUPS else DEFAULT_RUN_GROUP


def by_run_group(ctx: KelsoCtx, apps: Iterable[AppID]) -> list[tuple[str, list[AppID]]]:
  """The apps under their run_group, in the order the groups start."""
  groups: dict[str, list[AppID]] = {}
  for app in sorted(set(apps)):
    groups.setdefault(run_group(app, ctx), []).append(app)
  return [(name, groups[name]) for name in RUN_GROUPS if name in groups]


def app_status(observation: AppObservation, ctx: KelsoCtx) -> str:
  try:
    spec = ctx.loaded_spec(observation.app_id)
  except ValueError:
    spec = None
  return observation.status(*((spec.run_units, spec.one_shots) if spec else ()))


def _service(o: AppObservation, ctx: KelsoCtx) -> bool:
  return run_group(o.app_id, ctx) in SERVICE_RUN_GROUPS


def _stale(o: AppObservation, ctx: KelsoCtx) -> bool:
  return bool(o.changes_pending and o.running_count) or ctx.manifest_stale(o.app_id)


Member = Callable[[AppObservation, KelsoCtx], bool]

GROUPS: dict[str, tuple[str, Member]] = {
  "all": ("every loaded app", lambda o, ctx: True),
  "apps": ("run_group early, app or late", lambda o, ctx: not _service(o, ctx)),
  "svcs": ("run_group always, service or network", _service),
  "network": (
    "run_group network",
    lambda o, ctx: run_group(o.app_id, ctx) == "network",
  ),
  "running": ("something of it is running", lambda o, ctx: bool(o.running_count)),
  "stopped": ("nothing of it is running", lambda o, ctx: not o.running_count),
  "outdated": (
    "a new version or image is available",
    lambda o, ctx: bool(o.update_version or o.newer_images),
  ),
  "stale": ("its config or manifest changed since it started or loaded", _stale),
  "dev": ("loaded as a dev app", lambda o, ctx: ctx.dev_source(o.app_id) is not None),
}

GROUPS_HELP = "Groups: " + ", ".join(PREFIX + name for name in GROUPS)


def is_group(raw: str) -> bool:
  return raw.startswith(PREFIX)


def member(raw: str) -> Member:
  entry = GROUPS.get(raw.removeprefix(PREFIX))
  if entry is None:
    known = "\n".join(f"  {PREFIX}{name}: {desc}" for name, (desc, _) in GROUPS.items())
    raise ValueError(f"No group {raw}. The groups are:\n{known}")
  return entry[1]


def members(ctx: KelsoCtx, raw: str) -> list[AppID]:
  test = member(raw)
  return sorted(o.app_id for o in ctx.observations() if o.loaded and test(o, ctx))


def resolve_targets(ctx: KelsoCtx, raws: Iterable[str]) -> list[AppID]:
  """The apps the names and @groups stand for, each once."""
  apps: set[AppID] = set()
  for raw in raws:
    if is_group(raw):
      apps.update(members(ctx, raw))
    else:
      apps.add(ctx.resolve_app_id(raw, prefer_loaded=True))
  return sorted(apps)


def refuse_groups(raws: Iterable[str], verb: str, instead: str) -> None:
  """`start` and `stop` decide about named apps; a group goes to `up` or `down`."""
  for raw in raws:
    if is_group(raw):
      raise ValueError(
        f"`kelso {verb}` takes apps by name, not groups. "
        f"For a group, run `kelso {instead} {raw}`"
      )
