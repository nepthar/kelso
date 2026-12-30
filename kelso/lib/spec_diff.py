"""Compare two declarations of the same app without resolving host settings."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, replace

from kelso.lib.kproxy import endpoint_name
from kelso.lib.manifest import (
  AppSection,
  ConnectionEntry,
  CronEntry,
  HeaderBrowserSignIn,
  WebEntry,
)
from kelso.lib.spec import (
  AppCommand,
  AppConfig,
  AppPort,
  AppRoute,
  AppRunUnit,
  AppSpec,
  AppVolume,
)


@dataclass(frozen=True)
class Change[T]:
  before: T
  after: T


@dataclass(frozen=True)
class NamedDiff[T, D]:
  added: Mapping[str, T]
  removed: Mapping[str, T]
  changed: Mapping[str, D]

  def __bool__(self) -> bool:
    return bool(self.added or self.removed or self.changed)


type Changes[T] = NamedDiff[T, Change[T]]


@dataclass(frozen=True)
class RunUnitDiff:
  image: Change[str] | None
  command: Change[tuple[str, ...] | None] | None
  environment: Changes[str]
  mounts: Changes[str]
  restart: Change[str] | None
  startup_await: Change[bool] | None
  shell: Change[tuple[str, ...]] | None
  healthcheck: Change[tuple[str, ...] | None] | None
  connections: Change[frozenset[str]] | None
  mem_limit: Change[str | None] | None
  cpus: Change[float | None] | None
  compose_extra: Changes[object]

  def __bool__(self) -> bool:
    return any(getattr(self, f.name) for f in fields(self))


@dataclass(frozen=True)
class AppSpecDiff:
  app: Mapping[str, Change[str]]
  config: Changes[AppConfig]
  volumes: Changes[AppVolume]
  connections: Changes[ConnectionEntry]
  routes: Changes[AppRoute]
  ports: Changes[AppPort]
  run_units: NamedDiff[AppRunUnit, RunUnitDiff]
  commands: Changes[AppCommand]
  cron: Changes[CronEntry]

  def __bool__(self) -> bool:
    return any(getattr(self, f.name) for f in fields(self))


def _change[T](first: T, second: T) -> Change[T] | None:
  return None if first == second else Change(first, second)


def _named[T, D](
  first: Mapping[str, T], second: Mapping[str, T], compare: Callable[[T, T], D | None]
) -> NamedDiff[T, D]:
  return NamedDiff(
    added={k: second[k] for k in sorted(second.keys() - first.keys())},
    removed={k: first[k] for k in sorted(first.keys() - second.keys())},
    changed={
      k: diff
      for k in sorted(first.keys() & second.keys())
      if (diff := compare(first[k], second[k])) is not None
    },
  )


def _volume(first: AppVolume, second: AppVolume) -> Change[AppVolume] | None:
  # An omitted app source names the folder after the volume.
  if first.in_bundle == second.in_bundle and replace(first, src=second.src) == second:
    return None
  return Change(first, second)


def _connection(
  first: ConnectionEntry, second: ConnectionEntry
) -> Change[ConnectionEntry] | None:
  if isinstance(first, WebEntry) and isinstance(second, WebEntry):
    if first.desc == second.desc and set(map(endpoint_name, first.hosts)) == set(
      map(endpoint_name, second.hosts)
    ):
      return None
    return Change(first, second)
  return _change(first, second)


def _route_key(route: AppRoute) -> AppRoute:
  # Sign-in turns a TOML header table into a tuple, preserving file order.
  sign_in = route.sign_in
  if not sign_in:
    return route
  browser, client = sign_in.browser, sign_in.client
  if isinstance(browser, HeaderBrowserSignIn):
    browser = replace(browser, headers=tuple(sorted(browser.headers)))
  if client:
    client = replace(
      client,
      open_paths=tuple(sorted(client.open_paths)),
      login_paths=tuple(sorted(client.login_paths)),
    )
  return replace(route, sign_in=replace(sign_in, browser=browser, client=client))


def _route(first: AppRoute, second: AppRoute) -> Change[AppRoute] | None:
  return None if _route_key(first) == _route_key(second) else Change(first, second)


def _compose_key(value: object) -> object:
  # Compose accepts nested TOML values. Python equates true with 1.
  match value:
    case dict():
      return {k: _compose_key(v) for k, v in value.items()}
    case list():
      return [_compose_key(v) for v in value]
    case _:
      return type(value), value


def _compose(first: object, second: object) -> Change[object] | None:
  return None if _compose_key(first) == _compose_key(second) else Change(first, second)


def _mounts(unit: AppRunUnit) -> dict[str, str]:
  return {name: bound.guest_path for name, bound in unit.volumes.items()}


def _unit(first: AppRunUnit, second: AppRunUnit) -> RunUnitDiff | None:
  # Routes, ports and volume definitions belong to the app. The hostname
  # and Kelso labels are derived from the unit name, app ID and version.
  diff = RunUnitDiff(
    image=_change(first.image, second.image),
    command=_change(first.command, second.command),
    environment=_named(first.environment, second.environment, _change),
    mounts=_named(_mounts(first), _mounts(second), _change),
    restart=_change(first.restart, second.restart),
    startup_await=_change(first.startup_await, second.startup_await),
    shell=_change(first.shell, second.shell),
    healthcheck=_change(first.healthcheck, second.healthcheck),
    connections=_change(frozenset(first.connections), frozenset(second.connections)),
    mem_limit=_change(first.mem_limit, second.mem_limit),
    cpus=_change(first.cpus, second.cpus),
    compose_extra=_named(first.compose_extra, second.compose_extra, _compose),
  )
  return diff or None


def compare_specs(first: AppSpec, second: AppSpec) -> AppSpecDiff:
  if first.app != second.app:
    raise ValueError(f"Cannot compare different apps: {first.app} and {second.app}")

  # The app ID is already checked. run_group is a default in spec.config.
  before, after = first.manifest, second.manifest
  return AppSpecDiff(
    app={
      name: diff
      for name in AppSection.model_fields
      if name not in ("app_id", "run_group")
      and (diff := _change(getattr(before.app, name), getattr(after.app, name)))
    },
    config=_named(first.config, second.config, _change),
    volumes=_named(first.volumes, second.volumes, _volume),
    connections=_named(before.connections, after.connections, _connection),
    routes=_named(first.routes, second.routes, _route),
    ports=_named(first.ports, second.ports, _change),
    run_units=_named(first.run_units, second.run_units, _unit),
    commands=_named(first.commands, second.commands, _change),
    cron=_named(before.cron, after.cron, _change),
  )
