from collections.abc import Sequence, Set
from dataclasses import dataclass, replace
from pathlib import Path

from kelso.lib import kproxy
from kelso.lib.activity import Detached, capture_docker_output
from kelso.lib.app_inventory import no_bundle_message
from kelso.lib.apps import AppID, record_app_status
from kelso.lib.compose import blank_env, compose_env
from kelso.lib.docker import (
  DockerError,
  DockerTimeout,
  KelsoRunUnitStatus,
  container_image_id,
  docker_run_command,
  image_exists,
  image_id,
  server_major,
)
from kelso.lib.gateways import GatewayProviderError, GatewayProviderUnreachable
from kelso.lib.image_pins import (
  IMAGE_PINS_META,
  cached_pin_for,
  ensure_pins_for_spec,
  explicit_pin_for,
  load_valid_pins,
  serialize_pins,
  unit_never_pulls,
  unit_platform,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import RunState, changes_since_start
from kelso.lib.run_layout import (
  AppRunData,
  ConfigIssue,
  command_argv,
  load_run_data,
  write_compose,
)
from kelso.lib.spec import AppSpec
from kelso.lib.store import FAILURE, ROUTES_UNPUBLISHED, STOPPED_BY_OPERATOR
from kelso.lib.util import now_ts
from kelso.operations._common import container_recovery_message, logger
from kelso.operations.load import (
  LoadResult,
  check_same_version,
  link_host_volumes,
  load,
  materialize,
  refuse_dev_load,
  routes_behind_assignment,
  unlink_host_volumes,
  write_kproxy_rules,
)
from kelso.operations.routes import (
  preflight_app_routes,
  refuse_taken_subdomains,
  register_app_routes,
  take_down_routes,
)


def recovery_lines(app_id: AppID, issues: tuple[ConfigIssue, ...]) -> list[str]:
  lines = [f"{app_id} cannot start:"]
  for issue in issues:
    lines.append(f"  - {issue.problem}")
    if issue.fix:
      lines.append(f"    {issue.fix}")
  return lines


def _start_failed(app: AppID, ctx: KelsoCtx) -> None:
  ctx.app_store(app).set_meta(FAILURE, "start")
  record_app_status("start-failed", app, ctx)


def _running_container_ids(
  containers: Sequence[KelsoRunUnitStatus],
) -> dict[str, str]:
  return {
    c.run_unit: c.container_id
    for c in containers
    if c.state.lower() == "running" and c.run_unit and c.container_id
  }


def _ensure_start_pins(
  spec: AppSpec,
  run_data: AppRunData,
  ctx: KelsoCtx,
  *,
  containers: Sequence[KelsoRunUnitStatus] | None = None,
  only_units: Set[str] | None = None,
) -> AppRunData:
  store = ctx.app_store(spec.app)
  existing_raw = store.get_meta(IMAGE_PINS_META)
  existing = load_valid_pins(existing_raw, spec)
  targets = set(spec.run_units) if only_units is None else set(only_units)
  if targets <= existing.keys():
    return run_data
  seen = ctx.run_state(spec.app).containers if containers is None else containers
  pins = ensure_pins_for_spec(
    spec,
    existing_raw,
    running_containers=_running_container_ids(seen),
    allow_pull=True,
    only_units=only_units,
  )
  serialized = serialize_pins(pins)
  if serialized != existing_raw:
    store.set_meta(IMAGE_PINS_META, serialized)
    return replace(run_data, image_pins=pins)
  return run_data


def capture_running_pins(
  app: AppID, ctx: KelsoCtx, *, allow_unverified: bool = False
) -> None:
  spec = ctx.readable_spec(app)
  store = ctx.existing_app_store(app) if spec is not None else None
  if spec is None or store is None:
    return
  existing_raw = store.get_meta(IMAGE_PINS_META)
  existing = load_valid_pins(existing_raw, spec)
  if set(spec.run_units) <= existing.keys():
    return
  running = _running_container_ids(ctx.run_state(app).containers)
  if not running:
    return
  pins = ensure_pins_for_spec(
    spec, existing_raw, running_containers=running, allow_pull=False
  )
  unverified: list[str] = []
  for unit_name, cid in sorted(running.items()):
    unit = spec.run_units.get(unit_name)
    if (
      unit is None
      or unit_name in pins
      or explicit_pin_for(unit.image) is not None
      or unit_never_pulls(unit)
    ):
      continue
    platform = unit_platform(unit)
    cid_img = container_image_id(cid)
    resolved_cid_img = (
      image_id(cid_img, platform=platform) if (cid_img and platform) else cid_img
    )
    tag_img = image_id(unit.image, platform=platform)
    would_switch = (
      cached_pin_for(unit.image, platform) is not None
      or not image_exists(unit.image, platform=platform)
      or (bool(tag_img) and resolved_cid_img != tag_img)
    )
    if would_switch:
      unverified.append(f"{unit_name} ({unit.image})")
  if unverified:
    listed = ", ".join(unverified)
    if allow_unverified:
      logger.warning(
        "Could not establish running image pin for %s (%s); continuing explicit update.",
        app,
        listed,
      )
    else:
      raise ValueError(
        f"Cannot establish the running image digest for {app} ({listed}); "
        f"refusing to stop and risk switching builds. Run `kelso update {app}` "
        f"to establish image pins explicitly."
      )
  serialized = serialize_pins(pins)
  if serialized != existing_raw:
    store.set_meta(IMAGE_PINS_META, serialized)


def start(
  app: AppID, ctx: KelsoCtx, bundle: Path | None = None, *, dev: bool = False
) -> LoadResult:
  with ctx.locked(f"start {app}", app):
    paths = ctx.loaded_paths(app)

    if not ctx.is_loaded(app):
      if bundle is None:
        raise ValueError(no_bundle_message(app))
      result = load(app, bundle, ctx, dev=dev)
    else:
      spec = ctx.require_loaded_spec(app)
      run_data = load_run_data(spec, ctx)
      routes_changed = changes_since_start(
        ctx.config.app_config_path(app)
      ).routes or routes_behind_assignment(run_data, ctx)
      if routes_changed:
        take_down_routes(app, ctx)
      if routes_changed or any(issue.self_healing for issue in run_data.issues):
        run_data = materialize(spec, ctx)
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
    run_data = _ensure_start_pins(spec, run_data, ctx)
    result = LoadResult(spec, run_data)
    write_compose(spec, run_data, ctx)

    store = ctx.app_store(app)
    store.clear_flags(ROUTES_UNPUBLISHED)
    unreachable: GatewayProviderUnreachable | None = None
    try:
      preflight_app_routes(run_data, ctx)
    except GatewayProviderUnreachable as e:
      unreachable = e
    except GatewayProviderError as e:
      _start_failed(app, ctx)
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

    env = {**blank_env(paths.run_path), **run_data.config_env()}
    awaited = spec.awaited_unit
    if awaited is not None:
      was_running = bool(ctx.run_state(app).running_count)
      _run_awaited(app, awaited, paths.run_path, env, ctx, was_running=was_running)
    others = [unit for unit in spec.run_units if unit != awaited]
    try:
      docker_run_command(
        ["compose", "up", "-d", *(others if awaited else ())],
        cwd=paths.run_path,
        json_output=False,
        check=True,
        env=env,
      )
    except DockerError as e:
      _start_failed(app, ctx)
      raise ValueError(f"{e}\nCheck `kelso logs {app}`.") from e

    try:
      if unreachable is None:
        register_app_routes(run_data, ctx)
    except GatewayProviderUnreachable as e:
      unreachable = e
    except GatewayProviderError as e:
      store.set_meta(ROUTES_UNPUBLISHED, str(e))
      _start_failed(app, ctx)
      raise ValueError(
        f"{str(e).rstrip('.')}. Containers may still be running; run `kelso stop {app}` to stop them."
      ) from e
    if unreachable:
      store.set_meta(ROUTES_UNPUBLISHED, str(unreachable))
      logger.warning(
        "%s is running, but its routes are not published: %s. "
        "Run `kelso start %s` again once the gateway provider answers.",
        app,
        str(unreachable).rstrip("."),
        app,
      )

    # Everything on file is now what runs; `changes_since_start` counts from here.
    store.set_meta("started_at", now_ts())
    store.clear_flags(STOPPED_BY_OPERATOR, FAILURE)
    record_app_status("started", app, ctx)
    return result


# Attached, so its output reaches the console and the activity log as it runs.
# Its finished container stays, which `kelso ps` counts as a done one-shot.
def _run_awaited(
  app: AppID,
  unit: str,
  run_path: Path,
  env: dict[str, str],
  ctx: KelsoCtx,
  *,
  was_running: bool,
) -> None:
  logger.info("Running %s before the rest of %s", unit, app)
  with capture_docker_output():
    result = docker_run_command(
      ["compose", "up", "--exit-code-from", unit, "--no-log-prefix", unit],
      cwd=run_path,
      json_output=False,
      check=False,
      env=env,
    )
  if result.returncode != 0:
    # Up started what the unit depends on, kproxy included, which has no kelso
    # label: kelso would not see it to stop it. `stop` keeps the failed
    # container for `kelso logs`.
    if not was_running:
      docker_run_command(
        ["compose", "stop"], cwd=run_path, json_output=False, check=False, env=env
      )
    _start_failed(app, ctx)
    rest = "left running as it was" if was_running else "not started"
    raise ValueError(
      f"{unit} exited with code {result.returncode}, so the rest of {app} was "
      f"{rest}. Its output is above and in `kelso logs {app} {unit}`."
    )


def refuse_restart(app: AppID, ctx: KelsoCtx) -> None:
  if not ctx.is_loaded(app):
    raise ValueError(f"App {app} is not loaded; run `kelso start {app}` instead")


def restart(app: AppID, ctx: KelsoCtx) -> LoadResult:
  with ctx.locked(f"restart {app}", app):
    refuse_restart(app, ctx)
    if ctx.run_state(app).running_count:
      capture_running_pins(app, ctx)
      stop(app, ctx)
    return start(app, ctx)


WATCH_SECONDS = 5 * 60


def require_command(app_id: AppID, cmd_name: str, ctx: KelsoCtx) -> AppSpec:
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
  with ctx.app_lock(app_id, f"cmd {app_id}"):
    spec = require_command(app_id, cmd_name, ctx)
    entry = spec.commands[cmd_name]
    state = ctx.run_state(app_id)

    running = {c.run_unit for c in state.containers if c.state.lower() == "running"}
    argv = command_argv(spec.run_units[entry.run_unit], entry, args)
    env = compose_env(app_id, ctx)

    try:
      if entry.run_unit in running:
        return docker_run_command(
          ["compose", "exec", entry.run_unit, *argv],
          cwd=state.run_path,
          json_output=False,
          check=False,
          env=env,
          timeout=WATCH_SECONDS,
        ).returncode

      # Host binds are only linked while an app runs; restore them for the one-off
      # so compose mounts resolve, then tear them down again if nothing else is up.
      was_fully_stopped = state.running_count == 0
      run_data = load_run_data(spec, ctx)
      updated = _ensure_start_pins(
        spec,
        run_data,
        ctx,
        containers=state.containers,
        only_units={entry.run_unit},
      )
      if updated is not run_data:
        write_compose(spec, updated, ctx)
        run_data = updated
      if was_fully_stopped:
        link_host_volumes(spec, run_data)
      try:
        return docker_run_command(
          ["compose", "run", "--rm", "--no-deps", entry.run_unit, *argv],
          cwd=state.run_path,
          json_output=False,
          check=False,
          env=env,
          timeout=WATCH_SECONDS,
        ).returncode
      finally:
        if was_fully_stopped:
          unlink_host_volumes(state.run_path)
    except DockerTimeout as e:
      raise Detached(f"{cmd_name!r} is still running after {WATCH_SECONDS}s") from e


@dataclass(frozen=True)
class ReloadResult:
  load: LoadResult
  was_running: bool


def reload_app(
  app: AppID,
  bundle: Path,
  ctx: KelsoCtx,
  *,
  dev: bool = False,
) -> ReloadResult:
  with ctx.locked(f"load {app}", app):
    # Before the stop below, so a refusal leaves a running app running.
    if dev:
      refuse_dev_load(bundle, ctx)
    try:
      running = bool(ctx.run_state(app).running_count)
    except ValueError:
      running = False

    check_same_version(app, bundle, ctx)
    if running:
      capture_running_pins(app, ctx)
      stop(app, ctx)
    result = load(app, bundle, ctx, dev=dev)
    if running:
      start(app, ctx)
    return ReloadResult(load=result, was_running=running)


def stoppable(app_id: AppID, ctx: KelsoCtx) -> RunState:
  state = ctx.run_state(app_id)
  if not state.compose_exists:
    if state.containers:
      raise ValueError(container_recovery_message(app_id, ctx))
    raise ValueError(f"App {app_id} is not loaded; run `kelso load {app_id}` first")
  return state


def stop(
  app_id: AppID, ctx: KelsoCtx, *, action: str = "stopped", keep_stopped: bool = False
) -> None:
  with ctx.locked(f"stop {app_id}", app_id):
    state = stoppable(app_id, ctx)
    # An app the operator stopped is unpublished, first, so that visitors
    # stop arriving: its names leave the gateway and any relay behind it.
    # A stop that a start follows (restart, update, backup) keeps its routes.
    if keep_stopped:
      take_down_routes(app_id, ctx)

    try:
      docker_run_command(
        ["compose", "down"],
        cwd=state.run_path,
        json_output=False,
        check=True,
        env=blank_env(state.run_path),
      )
      unlink_host_volumes(state.run_path)
      store = ctx.app_store(app_id)
      store.clear_flags(FAILURE, ROUTES_UNPUBLISHED)
      if keep_stopped:
        store.set_meta(STOPPED_BY_OPERATOR, True)
      record_app_status(action, app_id, ctx)
    except DockerError as e:
      record_app_status("stop-failed", app_id, ctx)
      raise ValueError(str(e)) from e
