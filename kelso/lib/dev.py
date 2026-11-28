"""Dev mode: a bundle run apart from the apps kelso runs, under var/dev/<app>/.

A dev app keeps its config in `config.logtab` and its managed volume data in
`data/`; `run/` holds everything else and is rebuilt on every start. Dev mode
never touches kelsodb, conf/apps or var/run, and its containers carry
`kelso.dev` in place of `kelso.app_id`, so nothing outside this module sees
them.
"""

import ipaddress
import json
import shlex
import shutil
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from typing import Any

import yaml
from filelock import FileLock, Timeout

from kelso.lib import kproxy
from kelso.lib.apps import AppID
from kelso.lib.bundle import KelsoApp, app_id_from_path, is_pathlike, load_bundle
from kelso.lib.config import VOLUME_KINDS
from kelso.lib.configflow import ConfigField, ConfigRequest, ConfigResponse
from kelso.lib.configflow.app import (
  NETWORK_FIELD,
  VOLUME_PREFIX,
  changed_values,
  config_fields,
  network_field,
)
from kelso.lib.crypto import NoopCryptoEngine
from kelso.lib.docker import (
  DockerError,
  KelsoRunUnitStatus,
  docker_run_command,
  image_exists,
  load_unit_status,
  server_major,
)
from kelso.lib.kelso import KelsoCtx, lock_holder_hint, write_lock_holder
from kelso.lib.lifecycle.load import (
  apply_config_sets,
  link_host_volumes,
  rebuild_volume_links,
  set_network,
  write_kproxy_rules,
)
from kelso.lib.lifecycle.rootfs import run_as_root
from kelso.lib.lifecycle.run import blank_env, recovery_lines
from kelso.lib.lifecycle.updown import DEFAULT_WAIT, ensure_ready
from kelso.lib.manifest import PROXIED_MODES
from kelso.lib.run_layout import (
  AppRunData,
  AssignedPort,
  AssignedRoute,
  ConfigIssue,
  _project_name,
  build_run_data,
  make_compose_dict,
  store_subdomain,
  volume_links,
)
from kelso.lib.spec import KELSO_APP_ID_LABEL, AppSpec
from kelso.lib.store import AppStore

logger = getLogger("kelso.dev")

DEV_LABEL = "kelso.dev"
DEV_CONFIG_CMD = "kelso dev config"
# Disjoint from prod's default 10.250.0.0/16; checked against subnet_pool.
DEV_SUBNET_POOL = "10.251.0.0/16"
DEV_BIND = "127.0.0.1"

CONFIG_FILE = "config.logtab"
_PORT_TRIES = 32


@dataclass(frozen=True)
class DevPlan:
  app_id: AppID
  source: Path
  # app volume name -> the path inside `source` it is mounted from.
  mounts: dict[str, Path]
  spec: AppSpec
  run_data: AppRunData


@dataclass(frozen=True)
class DevTraffic:
  last_run: dict[str, Any]
  decided: dict[str, str]
  mode: str


def dev_root(ctx: KelsoCtx) -> Path:
  return ctx.config.var_root / "dev"


def dev_dir(app: AppID | str, ctx: KelsoCtx) -> Path:
  return dev_root(ctx) / app


def _run_dir(app: AppID | str, ctx: KelsoCtx) -> Path:
  return dev_dir(app, ctx) / "run"


def dev_project_name(app: AppID | str) -> str:
  return f"kelso_dev_{_project_name(str(app))}"


@contextmanager
def dev_locked(ctx: KelsoCtx, by: str) -> Iterator[None]:
  """Hold the one dev lock; raises at once if another dev command holds it."""
  path = ctx.config.lock_root / "dev.lock"
  lock = FileLock(path)
  try:
    lock.acquire(timeout=0)
  except Timeout:
    raise RuntimeError(
      f"Another `kelso dev` command is running.\n{lock_holder_hint(path)}"
      f"If none is, remove {path}"
    ) from None
  try:
    write_lock_holder(path, by)
    yield
  finally:
    lock.release()


def dev_units() -> dict[str, tuple[KelsoRunUnitStatus, ...]]:
  return load_unit_status(DEV_LABEL)


def dev_store(app: AppID | str, ctx: KelsoCtx) -> AppStore:
  return AppStore.from_path(dev_dir(app, ctx) / CONFIG_FILE, NoopCryptoEngine())


def dev_owner(app: AppID | str, ctx: KelsoCtx) -> Path | None:
  """The bundle `app`'s dev state was made for, or None if it has none."""
  if not (dev_dir(app, ctx) / CONFIG_FILE).is_file():
    return None
  saved = dev_store(app, ctx).get_meta("source")
  return Path(saved) if isinstance(saved, str) and saved else None


def claim_dev(app: AppID, source: Path, ctx: KelsoCtx) -> AppStore:
  """Open `app`'s dev store, recording `source` as the bundle it belongs to."""
  app_dir = dev_dir(app, ctx)
  app_dir.mkdir(parents=True, exist_ok=True)
  app_dir.chmod(0o700)
  store = dev_store(app, ctx)
  if store.get_meta("source") != str(source):
    store.set_meta("source", str(source))
  return store


def dev_app_ids(ctx: KelsoCtx) -> list[str]:
  root = dev_root(ctx)
  if not root.is_dir():
    return []
  return sorted(e.name for e in root.iterdir() if (e / CONFIG_FILE).is_file())


def resolve_dev_target(raw: str, ctx: KelsoCtx) -> tuple[AppID, Path | None]:
  """Resolve a bundle path or dev app id to `(app_id, source_path)`."""
  if is_pathlike(raw):
    source = Path(raw).expanduser().resolve()
    return app_id_from_path(source), source

  known = dev_app_ids(ctx)
  matches = [a for a in known if a == raw] or [
    a for a in known if a.endswith(f".{raw}")
  ]
  if not matches:
    raise ValueError(f"No dev app matching {raw!r}; `kelso dev ps` lists them")
  if len(matches) > 1:
    raise ValueError(f"{raw!r} matches several dev apps: {', '.join(matches)}")
  app = AppID(matches[0])
  return app, dev_owner(app, ctx)


def dev_spec_for(app: AppID, source: Path | None, ctx: KelsoCtx) -> AppSpec:
  if source is not None and source.exists():
    return load_bundle(source).app_spec()
  manifest = _run_dir(app, ctx) / "app_bundle" / "manifest.toml"
  if manifest.is_file():
    return AppSpec.from_file(manifest, app)
  raise ValueError(
    f"No bundle found for dev app {app}; pass the path to its .klso bundle"
  )


def dev_config_request(spec: AppSpec, store: AppStore) -> ConfigRequest:
  binds = store.list_binds()
  bind_fields = [
    ConfigField(
      name=f"{VOLUME_PREFIX}{name}",
      value=binds.get(name),
      desc=f"{volume.desc or f'Host volume that holds {name}'} (a path)",
    )
    for name, volume in spec.volumes.items()
    if volume.kind == "host"
  ]
  return ConfigRequest(
    title=str(spec.app),
    fields=(
      *config_fields(spec, store),
      *bind_fields,
      network_field(spec, store),
    ),
    note=spec.description,
    config_title="Dev config",
  )


def apply_dev_config(
  spec: AppSpec, response: ConfigResponse, store: AppStore
) -> list[str]:
  changed = changed_values(dev_config_request(spec, store), response)
  apply_config_sets(spec, [(n, v) for n, v in changed if "." not in n], store)
  for name, value in changed:
    if name.startswith(VOLUME_PREFIX):
      _bind(name.removeprefix(VOLUME_PREFIX), value, store)
    elif name == NETWORK_FIELD:
      set_network(spec, value, store)
  return [name for name, _ in changed]


def _bind(volname: str, raw: str, store: AppStore) -> None:
  path = Path(raw).expanduser().resolve()
  if not path.exists():
    raise ValueError(f"volume {volname}: {path} does not exist")
  store.set_bind(volname, str(path))


def _host_paths(
  spec: AppSpec, store: AppStore, issues: list[ConfigIssue]
) -> dict[str, Path]:
  binds = store.list_binds()
  paths = {}
  for name, volume in spec.volumes.items():
    if volume.kind != "host":
      continue
    bound = binds.get(name)
    fix = f"Bind with `{DEV_CONFIG_CMD} {spec.app} volume.{name}=<path>`"
    if bound is None:
      issues.append(ConfigIssue(f"volume {name}: not bound to a path", fix))
    elif not Path(bound).exists():
      issues.append(
        ConfigIssue(f"volume {name}: {bound} does not exist", fix, load_blocking=True)
      )
    else:
      paths[name] = Path(bound)
  return paths


def _port_is_free(port: int, proto: str) -> bool:
  kind = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
  with socket.socket(socket.AF_INET, kind) as probe:
    try:
      probe.bind((DEV_BIND, port))
      return True
    except OSError:
      return False


def _pick_free_port(proto: str, reserved: set[int]) -> int:
  kind = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
  for _ in range(_PORT_TRIES):
    with socket.socket(socket.AF_INET, kind) as probe:
      probe.bind((DEV_BIND, 0))
      port = int(probe.getsockname()[1])
    if port not in reserved:
      return port
  raise RuntimeError("Could not find a free local port for dev mode")


def _prod_ports(ctx: KelsoCtx) -> set[int]:
  if not ctx.config.kelsodb_path.is_file():
    return set()
  db = ctx.kelso_db
  return {
    int(entry["host_port"])
    for app_id in db.app_ids()
    for entry in (*db.list_routes(app_id).values(), *db.list_ports(app_id).values())
    if "host_port" in entry
  }


def _allocate_ports(
  spec: AppSpec, store: AppStore, ctx: KelsoCtx
) -> tuple[dict[str, AssignedRoute], dict[str, AssignedPort]]:
  """Host ports for each route and port, reusing last start's where still free."""
  if spec.network_mode == "host":
    return {}, {}
  saved = store.get_meta("dev_ports")
  prior: dict[str, int] = saved if isinstance(saved, dict) else {}
  reserved = _prod_ports(ctx)
  reserved |= {r.host_port for r in spec.routes.values() if not r.needs_allocation}
  reserved |= {p.host_port for p in spec.ports.values() if not p.needs_allocation}
  chosen: dict[str, int] = {}

  def host_port(key: str, entry: Any, proto: str) -> int:
    if not entry.needs_allocation:
      return entry.host_port
    prev = prior.get(key)
    if prev and prev not in reserved and _port_is_free(prev, proto):
      port = prev
    else:
      port = _pick_free_port(proto, reserved)
    reserved.add(port)
    chosen[key] = port
    return port

  subdomain = store_subdomain(spec, store) or str(spec.app)
  routes = {
    name: AssignedRoute(
      name=name,
      subdomain=route.subdomain(subdomain),
      run_unit_name=route.run_unit_name,
      host_port=host_port(f"route.{name}", route, "tcp"),
      container_port=route.container_port,
      scheme=route.scheme,
    )
    for name, route in spec.routes.items()
  }
  ports = {
    name: AssignedPort(
      name=name,
      run_unit_name=port.run_unit_name,
      host_port=host_port(f"port.{name}", port, port.proto),
      container_port=port.container_port,
      proto=port.proto,
    )
    for name, port in spec.ports.items()
  }
  store.set_meta("dev_ports", chosen)
  return routes, ports


def _allocate_subnet(app: AppID, store: AppStore, ctx: KelsoCtx) -> str:
  pool = ctx.config.subnet_pool
  if ipaddress.ip_network(DEV_SUBNET_POOL).overlaps(ipaddress.ip_network(pool)):
    raise ValueError(
      f"subnet_pool {pool} in config.toml overlaps {DEV_SUBNET_POOL}, which dev "
      f"mode runs kproxy in; move subnet_pool outside it"
    )
  saved = store.get_meta("dev_subnet")
  if isinstance(saved, str) and saved:
    return saved
  taken = {
    dev_store(other, ctx).get_meta("dev_subnet")
    for other in dev_app_ids(ctx)
    if other != app
  }
  for candidate in kproxy.subnets(DEV_SUBNET_POOL):
    if str(candidate) not in taken:
      store.set_meta("dev_subnet", str(candidate))
      return str(candidate)
  raise ValueError(
    f"No free dev subnets left in {DEV_SUBNET_POOL}; clear unused dev apps "
    "with `kelso dev clear <app>`"
  )


def prepare_dev(
  bundle: KelsoApp, spec: AppSpec, store: AppStore, ctx: KelsoCtx
) -> DevPlan:
  """Rebuild `run/` for `bundle` from scratch. The app must not be running."""
  source, app = bundle.path, bundle.app_id
  app_dir = dev_dir(app, ctx)
  run_dir = app_dir / "run"
  if run_dir.exists():
    shutil.rmtree(run_dir)
  run_dir.mkdir()

  app_root = source if source.is_dir() else None
  if app_root is None:
    bundle.extract_to(run_dir / "app_bundle")

  issues: list[ConfigIssue] = []
  routes, ports = _allocate_ports(spec, store, ctx)
  links = volume_links(
    spec,
    _host_paths(spec, store, issues),
    run_dir,
    {kind: app_dir / "data" / kind for kind in VOLUME_KINDS},
    issues,
    app_root=app_root,
  )
  mode = store.get_network_mode() or spec.network_mode
  run_data = build_run_data(
    spec,
    store,
    ctx.config,
    run_path=run_dir,
    routes=routes,
    ports=ports,
    links=links,
    subnet=_allocate_subnet(app, store, ctx) if mode in PROXIED_MODES else None,
    issues=issues,
    config_cmd=DEV_CONFIG_CMD,
    route_bind=DEV_BIND,
    port_bind=DEV_BIND,
    link_address=DEV_BIND,
  )
  if run_data.start_blockers:
    raise ValueError("\n".join(recovery_lines(app, run_data.start_blockers)))

  rebuild_volume_links(spec, run_data)
  link_host_volumes(spec, run_data)
  write_kproxy_rules(run_data)
  with open(run_dir / "compose.yml", "w") as f:
    yaml.safe_dump(_dev_compose(spec, run_data), f, sort_keys=False)

  mounts = {
    name: link.source
    for name, link in links.items()
    if app_root is not None and spec.volumes[name].kind == "app"
  }
  return DevPlan(app, source, mounts, spec, run_data)


def _dev_compose(spec: AppSpec, run_data: AppRunData) -> dict[str, Any]:
  compose = make_compose_dict(spec, run_data)
  compose["name"] = dev_project_name(spec.app)
  for service in compose["services"].values():
    service["restart"] = "no"
    labels = service.get("labels", {})
    if labels.pop(KELSO_APP_ID_LABEL, None) is not None:
      labels[DEV_LABEL] = str(spec.app)
  return compose


def _compose(app: AppID, args: list[str], ctx: KelsoCtx, **kwargs: Any) -> Any:
  run_dir = _run_dir(app, ctx)
  env = {**blank_env(run_dir), **kwargs.pop("env", {})}
  return docker_run_command(
    ["compose", *args], cwd=run_dir, json_output=False, env=env, **kwargs
  )


def dev_down(app: AppID, ctx: KelsoCtx) -> bool:
  """Stop and remove `app`'s dev containers; False if it had none."""
  if not dev_units().get(app):
    return False
  if (_run_dir(app, ctx) / "compose.yml").is_file():
    _compose(app, ["down"], ctx, check=True)
  else:
    docker_run_command(
      ["compose", "-p", dev_project_name(app), "down"], json_output=False, check=True
    )
  return True


def _check_kproxy(plan: DevPlan) -> None:
  if plan.run_data.restricted is None:
    return
  major = server_major()
  if major is None:
    raise RuntimeError("Unable to communicate with the docker daemon. Is it running?")
  if problem := kproxy.docker_too_old(major):
    raise RuntimeError(
      f"{plan.app_id} runs behind kproxy ({plan.run_data.network_mode}), and {problem}"
    )
  if not image_exists(kproxy.image_tag(plan.run_data.restricted.source)):
    logger.info(
      "Building kproxy, the proxy apps behind kproxy reach the network through. "
      "This happens once per kelso version and takes about a minute."
    )


def dev_up(plan: DevPlan, ctx: KelsoCtx) -> None:
  _check_kproxy(plan)
  try:
    _compose(plan.app_id, ["up", "-d"], ctx, check=True, env=plan.run_data.config_env())
  except DockerError as e:
    raise ValueError(str(e)) from e


def dev_run_foreground(plan: DevPlan, ctx: KelsoCtx) -> int:
  """Run `plan` attached to this terminal, and take it down when it ends."""
  _check_kproxy(plan)
  try:
    result = _compose(
      plan.app_id, ["up"], ctx, check=False, env=plan.run_data.config_env()
    )
  finally:
    try:
      dev_down(plan.app_id, ctx)
    except DockerError as e:
      logger.error("dev: leaving containers behind, `compose down` failed: %s", e)
  return result.returncode


def dev_wait(app: AppID, wait: float = DEFAULT_WAIT) -> None:
  ensure_ready(app, wait=wait, loader=dev_units, logs_cmd=f"kelso dev logs {app}")


def dev_traffic(app: AppID, spec: AppSpec, ctx: KelsoCtx) -> DevTraffic | None:
  """What a proxied dev app reached in its last run, if it is proxied."""
  store = dev_store(app, ctx)
  mode = store.get_network_mode() or spec.network_mode
  if mode not in PROXIED_MODES:
    return None
  path = _run_dir(app, ctx) / kproxy.KPROXY_RUN_DIR
  try:
    last = json.loads((path / kproxy.STATS_FILE).read_text())
  except (OSError, ValueError):
    return None
  return DevTraffic(last, store.list_hosts(), mode)


def dev_logs(app: AppID, extra_args: list[str], ctx: KelsoCtx) -> None:
  if not (_run_dir(app, ctx) / "compose.yml").is_file():
    raise ValueError(f"Dev app {app} has never started; `kelso dev start` it first")
  _compose(app, ["logs", *extra_args], ctx, check=True)


def dev_clear(app: AppID, ctx: KelsoCtx) -> bool:
  app_dir = dev_dir(app, ctx)
  if not app_dir.exists():
    return False
  if (app_dir / "data").exists():
    # Resolve the parent only: a link at `data` itself is removed, not followed.
    data = shlex.quote(str(app_dir.resolve() / "data"))
    run_as_root(f"remove dev volumes of {app}", f"rm -rf -- {data}", [app_dir])
  shutil.rmtree(app_dir)
  return True
