import io
import os
import pwd
import re
import shlex
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from logging import getLogger
from pathlib import Path
from typing import Any, TextIO

from filelock import FileLock, Timeout

from kelso.lib import kproxy
from kelso.lib.activity import ERROR, OK, Activity, Detached, begin_run, finish_run
from kelso.lib.app_inventory import no_bundle_message
from kelso.lib.apps import AppID, read_last_app_action, record_app_action
from kelso.lib.backup import (
  UPDATE,
  backup_app,
  create_repository,
  forget_expired,
  refuse_same_second,
  repository,
  run_id,
)
from kelso.lib.bundle import load_bundle
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.docker import (
  DockerError,
  DockerReturn,
  DockerTimeout,
  KelsoRunUnitStatus,
  docker_run_command,
  image_exists,
  load_kelso_run_unit_status,
  pull_image,
  server_major,
  sink_output,
)
from kelso.lib.kelso import KelsoCtx, write_lock_holder
from kelso.lib.lifecycle.loading import (
  LoadResult,
  check_same_version,
  container_recovery_message,
  link_host_volumes,
  load,
  materialize,
  preflight_app_routes,
  refuse_taken_subdomains,
  register_app_routes,
  take_down_routes,
  unlink_host_volumes,
  write_kproxy_rules,
)
from kelso.lib.observations import NEWER_IMAGES, RunState, changes_since_start
from kelso.lib.options import start_group_name
from kelso.lib.routes import RouteProviderError, RouteProviderUnreachable
from kelso.lib.run_layout import (
  ConfigIssue,
  command_argv,
  load_run_data,
  unit_commands,
  write_compose,
)
from kelso.lib.spec import AppSpec, CommandEntry
from kelso.lib.store import ROUTES_UNPUBLISHED
from kelso.lib.util import now_ts

logger = getLogger("kelso.lifecycle")


def recovery_lines(app_id: AppID, issues: tuple[ConfigIssue, ...]) -> list[str]:
  lines = [f"{app_id} cannot start:"]
  for issue in issues:
    lines.append(f"  - {issue.problem}")
    if issue.fix:
      lines.append(f"    {issue.fix}")
  return lines


def prepare_start(
  app: AppID, ctx: KelsoCtx, bundle: Path | None = None
) -> tuple[LoadResult, RouteProviderUnreachable | None]:
  """All of `start` up to `compose up`, and why its routes can't be published."""
  with ctx.locked(f"start {app}", app):
    paths = ctx.loaded_paths(app)

    if not ctx.is_loaded(app):
      if bundle is None:
        raise ValueError(no_bundle_message(app))
      result = load(app, bundle, ctx)
    else:
      spec = ctx.require_loaded_spec(app)
      run_data = load_run_data(spec, ctx)
      routes_changed = changes_since_start(ctx.config.app_config_path(app)).routes
      if routes_changed:
        take_down_routes(app, ctx)
      if routes_changed or any(issue.self_healing for issue in run_data.issues):
        run_data, _ = materialize(spec, ctx)
      result = LoadResult(spec, run_data)

    spec, run_data = result.spec, result.run_data
    if run_data.start_blockers:
      raise ValueError("\n".join(recovery_lines(app, run_data.start_blockers)))
    refuse_taken_subdomains(run_data, ctx)
    if run_data.restricted is not None:
      major = server_major()
      if major is None:
        raise RuntimeError(
          "Unable to communicate with the docker daemon. Is it running?"
        )
      if problem := kproxy.docker_too_old(major):
        raise RuntimeError(
          f"{app} runs behind kproxy ({run_data.network_mode}), and {problem}"
        )

    if not paths.compose_path.is_file():
      raise ValueError(f"App {app} is not loaded; run `kelso load {app}` first")
    # From what runs now, so a moved route_address is bound where it resolves.
    write_compose(spec, run_data, ctx)

    unreachable: RouteProviderUnreachable | None = None
    try:
      preflight_app_routes(run_data, ctx)
    except RouteProviderUnreachable as e:
      unreachable = e
    except RouteProviderError as e:
      record_app_action("start-failed", app, ctx)
      raise ValueError(str(e)) from e

    # Rebuilt from scratch every start, so a bind recorded since the last one --
    # loading does not touch these -- takes effect now.
    link_host_volumes(spec, run_data)
    write_kproxy_rules(run_data)
    if run_data.restricted is not None and not image_exists(
      kproxy.image_tag(run_data.restricted.source)
    ):
      logger.info(
        "Building kproxy, the proxy apps behind kproxy reach the network through. "
        "This happens once per kelso version and takes about a minute."
      )
    return result, unreachable


def start(app: AppID, ctx: KelsoCtx, bundle: Path | None = None) -> LoadResult:
  """Start the app, loading it from `bundle` first if it is not loaded."""
  with ctx.locked(f"start {app}", app):
    result, unreachable = prepare_start(app, ctx, bundle)
    run_data = result.run_data
    run_path = ctx.loaded_paths(app).run_path

    try:
      env = {**blank_env(run_path), **run_data.config_env()}
      _compose(run_path, "up", "-d", env=env)
    except DockerError as e:
      record_app_action("start-failed", app, ctx)
      raise ValueError(str(e)) from e

    try:
      if unreachable is None:
        register_app_routes(run_data, ctx)
    except RouteProviderUnreachable as e:
      unreachable = e
    except RouteProviderError as e:
      record_app_action("start-failed", app, ctx)
      raise ValueError(
        f"{e}. Containers may still be running; run `kelso stop {app}` to stop them."
      ) from e
    if unreachable:
      logger.warning(
        "%s is running, but its routes are not published: %s. "
        "Run `kelso start %s` again once the route provider answers.",
        app,
        unreachable,
        app,
      )

    store = ctx.app_store(app)
    store.set_meta(ROUTES_UNPUBLISHED, str(unreachable) if unreachable else None)
    # Everything on file is now what runs; `changes_since_start` counts from here.
    store.set_meta("started_at", now_ts())
    record_app_action("started", app, ctx)
    return result


def restart(app: AppID, ctx: KelsoCtx) -> LoadResult:
  with ctx.locked(f"restart {app}", app):
    if not ctx.is_loaded(app):
      raise ValueError(f"App {app} is not loaded; run `kelso start {app}` instead")
    if ctx.run_state(app).running_count:
      stop(app, ctx)
    return start(app, ctx)


def compose_env(app_id: AppID, ctx: KelsoCtx) -> dict[str, str]:
  paths = ctx.loaded_paths(app_id)
  env = blank_env(paths.run_path)
  try:
    spec = AppSpec.from_file(paths.manifest_path, app_id)
    env.update(load_run_data(spec, ctx).config_env())
  except ValueError as e:
    logger.debug("no config env for %s: %s", app_id, e)
  return env


# How long kelso watches a command before it detaches.
WATCH_SECONDS = 5 * 60

_PLACEHOLDER = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)")


def blank_env(run_path: Path) -> dict[str, str]:
  try:
    text = (run_path / "compose.yml").read_text()
  except FileNotFoundError:
    return {}
  return dict.fromkeys(_PLACEHOLDER.findall(text), "")


def _compose(
  run_path: Path, *args: str, env: dict[str, str], check: bool = True, **kw: Any
) -> DockerReturn:
  return docker_run_command(
    ["compose", *args], cwd=run_path, json_output=False, check=check, env=env, **kw
  )


def _loaded_state(app_id: AppID, ctx: KelsoCtx) -> RunState:
  state = ctx.run_state(app_id)
  if not state.compose_exists:
    raise ValueError(f"App {app_id} is not loaded; run `kelso load {app_id}` first")
  return state


def logs(app_id: AppID, extra_args: list[str], ctx: KelsoCtx) -> None:
  run_path = _loaded_state(app_id, ctx).run_path
  _compose(run_path, "logs", *(extra_args or []), env=compose_env(app_id, ctx))


def logs_text(app_id: AppID, ctx: KelsoCtx, *, tail: int) -> str:
  run_path = _loaded_state(app_id, ctx).run_path
  captured = io.StringIO()
  with sink_output(captured):
    args = ("logs", "--no-color", "--tail", str(tail))
    _compose(run_path, *args, check=False, env=compose_env(app_id, ctx))
  return captured.getvalue()


def require_command(app_id: AppID, cmd_name: str, ctx: KelsoCtx) -> AppSpec:
  """The loaded spec, once it is known to declare `cmd_name`."""
  if not ctx.loaded_paths(app_id).compose_path.is_file():
    raise ValueError(f"App {app_id} is not loaded; run `kelso load {app_id}` first")
  spec = ctx.require_loaded_spec(app_id)
  if cmd_name not in spec.commands:
    available = ", ".join(sorted(spec.commands)) or "(none)"
    raise ValueError(
      f"Unknown command {cmd_name!r} for {app_id}; "
      f"available: {available}. List with `kelso cmd {app_id}`"
    )
  return spec


def run_command(
  app_id: AppID,
  cmd_name: str,
  args: list[str],
  ctx: KelsoCtx,
) -> int:
  """Run a manifest command, holding only the app lock."""
  with ctx.app_lock(app_id, f"cmd {app_id}"):
    spec = require_command(app_id, cmd_name, ctx)
    entry = spec.commands[cmd_name]
    unit = entry.run_unit
    state = ctx.run_state(app_id)

    running = {c.run_unit for c in state.containers if c.state.lower() == "running"}
    argv = command_argv(spec.run_units[unit], entry, args)
    env = compose_env(app_id, ctx)
    how = ("exec", unit) if unit in running else ("run", "--rm", "--no-deps", unit)

    # Host binds are only linked while an app runs; restore them for the one-off
    # so compose mounts resolve, then tear them down again if nothing else is up.
    relink = unit not in running and state.running_count == 0
    if relink:
      link_host_volumes(spec, load_run_data(spec, ctx))
    try:
      return _compose(
        state.run_path, *how, *argv, check=False, env=env, timeout=WATCH_SECONDS
      ).returncode
    except DockerTimeout as e:
      raise Detached(f"{cmd_name!r} is still running after {WATCH_SECONDS}s") from e
    finally:
      if relink:
        unlink_host_volumes(state.run_path)


@dataclass(frozen=True)
class ReloadResult:
  load: LoadResult
  # Whether the app was running when the reload began, and so was started
  # again at the end. A reload never starts an app that was not running.
  was_running: bool


def reload_app(
  app: AppID,
  bundle: Path,
  ctx: KelsoCtx,
) -> ReloadResult:
  with ctx.locked(f"load {app}", app):
    try:
      running = bool(ctx.run_state(app).running_count)
    except ValueError:
      # Never loaded, so nothing to stop -- loading below is the whole job.
      running = False

    check_same_version(app, bundle, ctx)
    if running:
      stop(app, ctx)
    result = load(app, bundle, ctx)
    if running:
      start(app, ctx)
    return ReloadResult(load=result, was_running=running)


def stop(app_id: AppID, ctx: KelsoCtx, *, action: str = "stopped") -> None:
  with ctx.locked(f"stop {app_id}", app_id):
    # Routes stay published; `up` skips an app whose last action is "stopped".
    state = ctx.run_state(app_id)
    if not state.compose_exists:
      if state.containers:
        raise ValueError(container_recovery_message(app_id, ctx))
      raise ValueError(f"App {app_id} is not loaded; run `kelso load {app_id}` first")

    try:
      _compose(state.run_path, "down", env=blank_env(state.run_path))
      unlink_host_volumes(state.run_path)
      record_app_action(action, app_id, ctx)
    except DockerError as e:
      record_app_action("stop-failed", app_id, ctx)
      raise ValueError(str(e)) from e


# kelsod raises only this one to INFO, to narrate group 0 at boot and shutdown.
group_logger = getLogger("kelso.lifecycle.updown")

DEFAULT_WAIT = 60
SETTLE = 10
KELSOD_GROUPS = range(0, 1)
# What stopping a group records for each app, so raising it starts them again.
DOWN_ACTION = "down"


def start_groups(ctx: KelsoCtx, which: Iterable[int]) -> list[tuple[int, list[AppID]]]:
  which = set(which)
  groups: dict[int, list[AppID]] = {}
  for app_id in sorted(ctx.inventory.loaded):
    app = AppID(app_id)
    # A bundle may make start_group required; unset, it waits with the default
    # group, and `start` is what says it needs setting.
    order = int(ctx.app_option(app, "start_group"))
    if order in which:
      groups.setdefault(order, []).append(app)
  return sorted(groups.items())


def up(
  ctx: KelsoCtx, target: int = 9, *, wait: float = DEFAULT_WAIT, resume: bool = False
) -> list[str]:
  return _up(ctx, range(1, target + 1), wait, resume=resume)


def down(ctx: KelsoCtx, target: int = 0) -> list[str]:
  return _down(ctx, range(target + 1, 10))


def start_kelsod_group(ctx: KelsoCtx) -> list[str]:
  return _up(ctx, KELSOD_GROUPS, None)


def stop_kelsod_group(ctx: KelsoCtx) -> list[str]:
  return _down(ctx, KELSOD_GROUPS)


def _up(
  ctx: KelsoCtx, groups: Iterable[int], wait: float | None, *, resume: bool = False
) -> list[str]:
  problems: list[str] = []
  for order, apps in start_groups(ctx, groups):
    group_logger.info("Starting run group %s", start_group_name(order))
    waiting = []
    for app in apps:
      last = read_last_app_action(app, ctx)
      if last == "stopped":
        group_logger.info("  %s: stopped with `kelso stop`, left stopped", app)
        continue
      if resume and last != "started":
        group_logger.info("  %s: not running before, left alone", app)
        continue
      try:
        with ctx.locked(f"up {app}", app):
          # docker leaves a unit it stopped cleanly at shutdown down, so some
          # units running does not mean the app is.
          units = ctx.run_state(app).containers
          if units and all(unit.state.lower() == "running" for unit in units):
            group_logger.info("  %s: already running", app)
          else:
            start(app, ctx)
            group_logger.info("  %s: started", app)
        waiting.append(app)
      except (ValueError, RuntimeError) as error:
        problems.append(f"{app}: {error}")
        group_logger.warning("  %s: failed: %s", app, error)
    for app in wait_ready(waiting, wait) if wait is not None else ():
      problems.append(f"{app}: not ready after {wait:g}s")
      group_logger.warning("  %s: not ready after %gs; going on", app, wait)
  return problems


def _down(ctx: KelsoCtx, groups: Iterable[int]) -> list[str]:
  problems: list[str] = []
  for order, apps in reversed(start_groups(ctx, groups)):
    running = [app for app in apps if ctx.run_state(app).running_count]
    if not running:
      continue
    group_logger.info("Stopping run group %s", start_group_name(order))
    for app in running:
      try:
        with ctx.locked(f"down {app}", app):
          stop(app, ctx, action=DOWN_ACTION)
        group_logger.info("  %s: stopped", app)
      except (ValueError, RuntimeError) as error:
        problems.append(f"{app}: {error}")
        group_logger.warning("  %s: failed: %s", app, error)
  return problems


Loader = Callable[[], dict[str, tuple[KelsoRunUnitStatus, ...]]]


def wait_ready(
  apps: list[AppID],
  wait: float = DEFAULT_WAIT,
  *,
  loader: Loader | None = None,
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
  loader: Loader | None = None,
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


@dataclass(frozen=True)
class UpdateResult:
  previous: str | None
  version: str
  # The backup of the version it replaced; None when told not to take one.
  backup: str | None
  was_running: bool
  started: bool = False

  def summary(self, app: AppID) -> str:
    if self.previous == self.version:
      first = (
        f"Reloaded {app} at {self.version}: its source changed without a new "
        f"version number"
      )
    else:
      first = (
        f"Updated {app} from {self.previous or 'an unrecorded version'} to "
        f"{self.version}"
      )
    lines = [first]
    if self.backup:
      lines.append(f"  backup {self.backup} holds the version it replaced")
    if self.was_running:
      lines.append(f"Restarted {app}")
    elif self.started:
      lines.append(f"Started {app}")
    return "\n".join(lines)


def update_source(app: AppID, ctx: KelsoCtx) -> Path:
  if not ctx.is_loaded(app):
    raise ValueError(f"App {app} is not loaded; run `kelso load {app}` first")
  origin = ctx.loaded_origin(app)
  if origin is None or not origin.exists():
    raise ValueError(
      f"App {app} was loaded from {origin or 'a source kelso did not record'}, "
      f"which is gone. Load it again from where it lives now with `kelso load`."
    )
  return origin


def update_spec(app: AppID, ctx: KelsoCtx) -> AppSpec:
  try:
    return load_bundle(update_source(app, ctx)).app_spec()
  except ValueError as e:
    raise ValueError(f"Nothing changed: {app}'s source does not parse. {e}") from e


def update(
  app: AppID,
  ctx: KelsoCtx,
  *,
  backup: bool = True,
  start_after: bool = False,
  wait: float = DEFAULT_WAIT,
) -> UpdateResult:
  source = update_source(app, ctx)
  spec = update_spec(app, ctx)

  for image in sorted({unit.image for unit in spec.run_units.values()}):
    logger.info("Pulling %s", image)
    pull_image(image)

  by = f"update {app}"
  previous = ctx.app_store(app).get_meta("loaded_version")
  with ctx.app_lock(app, by):
    with ctx.kelso_lock(by):
      running = bool(ctx.run_state(app).running_count)
      if running:
        stop(app, ctx)
    name = None
    if backup:
      try:
        restic = repository(ctx)
        create_repository(ctx, restic)
        run = run_id()
        refuse_same_second(restic, run, app)
        name = backup_app(app, ctx, restic, reason=UPDATE, run=run).id
        forget_expired(ctx, restic, prune=False)
      except Exception as e:
        if running:
          with ctx.kelso_lock(by):
            start(app, ctx)
        raise ValueError(
          f"Nothing changed: backing up {app} before updating failed. Fix the "
          f"problem below, or pass --no-backup to update without one.\n{e}"
        ) from e

    should_start = running or start_after
    with ctx.kelso_lock(by):
      try:
        load(app, source, ctx, version_change=True)
      except Exception as e:
        back = (
          f"run `kelso restore {app} {name}`." if name else "load the old bundle again."
        )
        raise RuntimeError(
          f"{e}\n{app} is stopped. To go back to "
          f"{previous or 'the old version'}, {back}"
        ) from e
      record_app_action(
        "updated",
        app,
        ctx,
        version=spec.version,
        previous=previous or "",
        backup=name or "",
      )
      store = ctx.app_store(app)
      if store.get_meta(NEWER_IMAGES):
        store.set_meta(NEWER_IMAGES, None)
      if should_start:
        start(app, ctx)
    if should_start:
      ensure_ready(app, wait=wait, backup=name)
  return UpdateResult(previous, spec.version, name, running, should_start)


# docker cannot end an exec: killing the client leaves its shell running.
PID_MARKER = re.compile(rb"\x1b\]697;kelso-pid=(\d+)\x07")


@dataclass(frozen=True)
class ShellCommand:
  app_id: AppID
  unit: str
  unit_shell: tuple[str, ...]
  docker_args: list[str]
  cwd: Path
  env: dict[str, str]
  commands: tuple[CommandEntry, ...]


def shell_command(
  app: str,
  unit: str,
  ctx: KelsoCtx,
  *,
  announce_pid: bool = False,
) -> ShellCommand:
  app_id = ctx.resolve_app_id(app, prefer_loaded=True)
  state = _loaded_state(app_id, ctx)
  running = sorted(c.run_unit for c in state.containers if c.state.lower() == "running")
  if unit not in running:
    if running:
      raise ValueError(
        f"{unit} is not running in {app_id}; running units: {', '.join(running)}"
      )
    raise ValueError(f"{app_id} is not running; run `kelso start {app_id}` first")
  spec = ctx.require_loaded_spec(app_id)
  unit_shell = tuple(spec.run_units[unit].shell)
  prompt = f"{app_id.stem}:{unit}"
  script = "command -v bash >/dev/null 2>&1 && exec bash || exec sh"
  if announce_pid:
    script = "printf '\\033]697;kelso-pid=%s\\007' $$; " + script
  # bash's rc files set PS1 after the environment does; PROMPT_COMMAND runs later.
  rc = f'PROMPT_COMMAND=PS1="{prompt} \\$ "; unset PROMPT_COMMAND'
  return ShellCommand(
    app_id=app_id,
    unit=unit,
    unit_shell=unit_shell,
    docker_args=[
      *("compose", "exec", "-e", f"PS1={prompt} $ ", "-e", rc),
      *(unit, *unit_shell, script),
    ],
    cwd=state.run_path,
    env=compose_env(app_id, ctx),
    commands=tuple(unit_commands(spec, unit)),
  )


def hangup_args(cmd: ShellCommand, pid: int) -> list[str]:
  return ["compose", "exec", "-T", cmd.unit, *cmd.unit_shell, f"kill -HUP {pid}"]


def host_shell() -> tuple[list[str], Path]:
  user = pwd.getpwuid(os.getuid())
  return [user.pw_shell or "/bin/sh", "-l"], Path(user.pw_dir)


class ShellRecord:
  def __init__(
    self,
    ctx: KelsoCtx,
    app_id: AppID | None,
    args: dict[str, str],
    *,
    started_by: str,
  ):
    self.ctx = ctx
    self.app_id = app_id
    self.started_by = started_by
    self.started = datetime.now(UTC)
    self.log = begin_run(ctx, "shell", args, app_id=app_id, started=self.started)

  def close(self, ending: str, *, ok: bool = True) -> None:
    with open(self.ctx.config.activity_root / self.log, "a", encoding="utf-8") as f:
      f.write(f"Session {ending}\n")
    finish_run(
      self.ctx,
      self.log,
      "shell",
      app_id=self.app_id,
      status=OK if ok else ERROR,
      started=self.started,
      finished=datetime.now(UTC),
      started_by=self.started_by,
    )


SCHEDULED = "scheduled"
SKIP = "skip"
DISABLED = "disabled"


@dataclass(frozen=True)
class CronRun:
  app_id: AppID
  name: str
  command: str
  args: str
  schedule: str
  # Aware, in the host's local zone.
  next_at: datetime
  # Whether the unit its command runs in is up; a tick skips it otherwise.
  runnable: bool
  enabled: bool = True

  @property
  def status(self) -> str:
    if not self.enabled:
      return DISABLED
    return SCHEDULED if self.runnable else SKIP


def cron_runs(ctx: KelsoCtx) -> list[CronRun]:
  last_ran = {
    key.removeprefix("apps/"): entry.value
    for key, entry in ctx.activity_log.scan("apps/").items()
    if "/cron/" in key
  }
  now = datetime.now(UTC)
  runs = []
  for observation in ctx.observations():
    try:
      spec = ctx.loaded_spec(observation.app_id) if observation.loaded else None
    except ValueError as e:
      logger.error("cron jobs for %s skipped: %s", observation.app_id, e)
      continue
    if spec is None or not spec.cron:
      continue
    app = observation.app_id
    up = {c.run_unit for c in observation.containers if c.state.lower() == "running"}
    store = ctx.app_store(app)
    loaded_at = store.get_meta("loaded_at")
    disabled = store.disabled_cron()
    for name, entry in spec.cron.items():
      since = last_ran.get(f"{app}/cron/{name}") or loaded_at
      runs.append(
        CronRun(
          app_id=app,
          name=name,
          command=entry.command,
          args=entry.args,
          schedule=entry.schedule,
          next_at=_next(entry.schedule, _instant(since) if since else now),
          runnable=spec.commands[entry.command].run_unit in up,
          enabled=name not in disabled,
        )
      )
  return sorted(runs, key=lambda run: (run.next_at, run.app_id, run.name))


def tick(
  ctx: KelsoCtx, *, by: str, started_by: str, echo: TextIO | None = None
) -> list[CronRun] | None:
  path = cron_lock_path(ctx)
  lock = FileLock(path)
  try:
    lock.acquire(timeout=0)
  except Timeout:
    return None
  try:
    write_lock_holder(path, by)
    now = datetime.now(UTC)
    ran = []
    for run in cron_runs(ctx):
      if run.next_at > now or not run.runnable or not run.enabled:
        continue
      try:
        _run_cron(run, ctx, echo, started_by)
      except Exception as e:  # noqa: BLE001 - one failed job must not end the tick
        logger.warning("cron %s of %s failed: %s", run.name, run.app_id, e)
      ran.append(run)
    return ran
  finally:
    lock.release()


def cron_lock_path(ctx: KelsoCtx) -> Path:
  return ctx.config.lock_root / "cron.lock"


def set_cron_enabled(ctx: KelsoCtx, app: AppID, name: str, enabled: bool) -> None:
  """A disabled job is skipped until enabled; then it is due as if never off."""
  jobs = ctx.require_loaded_spec(app).cron
  if name not in jobs:
    have = ", ".join(jobs) or "none"
    raise ValueError(f"{app} has no cron job {name!r}; its cron jobs: {have}")
  ctx.app_store(app).set_cron_disabled(name, not enabled)
  logger.info("%s cron job %s of %s", "Enabled" if enabled else "Disabled", name, app)


def _run_cron(
  run: CronRun, ctx: KelsoCtx, echo: TextIO | None, started_by: str
) -> None:
  by = f"cron {run.app_id} {run.name}"
  with ctx.app_lock(run.app_id, by):
    # Recorded before it runs, so a job that crashes waits for its next time
    # rather than running again every tick.
    with ctx.kelso_lock(by):
      ctx.activity_log.write(f"apps/{run.app_id}/cron/{run.name}", now_ts())
    args = {"job": run.name, "command": run.command}
    with Activity(
      ctx, "cron", app=run.app_id, args=args, echo=echo, started_by=started_by
    ):
      code = run_command(run.app_id, run.command, shlex.split(run.args), ctx)
      if code != 0:
        raise RuntimeError(f"{run.command!r} exited with status {code}")


def _instant(text: str) -> datetime:
  return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _next(schedule: str, since: datetime) -> datetime:
  local = since.astimezone().replace(tzinfo=None)
  return CronSchedule.parse(schedule).next_after(local).astimezone()
