import json
import shlex
import shutil
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from kelso.lib import kproxy
from kelso.lib.apps import AppID
from kelso.lib.bundle import app_id_from_path, is_pathlike, load_bundle
from kelso.lib.config import PLACEHOLDER_DOMAIN, VOLUME_KINDS
from kelso.lib.configflow import ConfigField, ConfigRequest, ConfigResponse
from kelso.lib.configflow.app import NETWORK_FIELD, VOLUME_PREFIX
from kelso.lib.crypto import DevCryptoEngine
from kelso.lib.docker import (
  DockerError,
  KelsoRunUnitStatus,
  docker_run_command,
  image_exists,
  load_dev_run_unit_status,
  server_major,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle._common import logger
from kelso.lib.lifecycle.load import (
  _make_link,
  _make_nested_mountpoints,
  _make_shared_dirs,
  write_kproxy_rules,
)
from kelso.lib.lifecycle.rootfs import run_as_root
from kelso.lib.lifecycle.run import blank_env, recovery_lines
from kelso.lib.lifecycle.updown import DEFAULT_WAIT, ensure_ready
from kelso.lib.manifest import NETWORK_MODES, PROXIED_MODES
from kelso.lib.options import APP_OPTIONS, validate_option
from kelso.lib.run_layout import (
  AppRunData,
  AssignedPort,
  AssignedRoute,
  ConfigIssue,
  ConfigValue,
  Restricted,
  VolumeLink,
  _host_mounts,
  _http_addresses,
  _ingress,
  _load_connections,
  _project_name,
  _route_urls,
  make_compose_dict,
)
from kelso.lib.secrets import SecretGenerationError, generate_secret
from kelso.lib.spec import (
  KELSO_DEV_LABEL,
  KELSO_DEV_SOURCE_LABEL,
  AppSpec,
)
from kelso.lib.store import AppStore

# Disjoint from prod's 10.250.0.0/16 so dev kproxy networks never collide.
DEV_SUBNET_POOL = "10.251.0.0/16"

_PORT_TRIES = 32


@dataclass(frozen=True)
class DevPlan:
  app_id: AppID
  dev_dir: Path
  source: Path
  mounts: dict[str, Path]
  spec: AppSpec
  run_data: AppRunData


@dataclass(frozen=True)
class DevStopResult:
  app_id: AppID
  spec: AppSpec | None
  last_run: dict[str, Any] | None
  decided: dict[str, str]
  network_mode: str


def dev_project_name(app: AppID | str) -> str:
  return f"kelso_dev_{_project_name(str(app))}"


def dev_store(app: AppID | str, ctx: KelsoCtx) -> AppStore:
  dev_dir = ctx.config.dev_app_path(app)
  dev_dir.mkdir(parents=True, exist_ok=True)
  dev_dir.chmod(0o700)
  return AppStore.from_path(dev_dir / "config.logtab", DevCryptoEngine())


def dev_ps() -> dict[str, tuple[KelsoRunUnitStatus, ...]]:
  return load_dev_run_unit_status()


def resolve_dev_target(raw: str, ctx: KelsoCtx) -> tuple[AppID, Path | None]:
  """Resolve a bundle path or dev app id to `(app_id, source_path)`."""
  if is_pathlike(raw):
    source = Path(raw).expanduser().resolve()
    return app_id_from_path(source), source

  candidates: dict[str, Path | None] = {}
  for app_id, units in load_dev_run_unit_status().items():
    src = next((u.dev_source for u in units if u.dev_source), "")
    candidates[app_id] = Path(src) if src else None
  if ctx.config.dev_root.is_dir():
    for entry in sorted(ctx.config.dev_root.iterdir()):
      if not entry.is_dir():
        continue
      try:
        AppID(entry.name)
      except ValueError:
        continue
      if entry.name not in candidates:
        cfg = entry / "config.logtab"
        saved = (
          AppStore.from_path(cfg, DevCryptoEngine()).get_meta("source")
          if cfg.is_file()
          else None
        )
        candidates[entry.name] = Path(saved) if saved else None

  exact = [a for a in candidates if a == raw]
  matches = exact or [a for a in candidates if a.endswith(f".{raw}")]
  if not matches:
    raise ValueError(
      f"No dev app matching {raw!r}; `kelso dev ps` lists running dev apps"
    )
  if len(matches) > 1:
    listed = ", ".join(sorted(matches))
    raise ValueError(f"{raw!r} matches several dev apps: {listed}")
  app_id = matches[0]
  return AppID(app_id), candidates[app_id]


def dev_spec_for(app: AppID, source: Path | None, ctx: KelsoCtx) -> AppSpec:
  if source is not None and source.exists():
    return load_bundle(source).app_spec()
  manifest = ctx.config.dev_app_path(app) / "app_bundle" / "manifest.toml"
  if manifest.is_file():
    return AppSpec.from_file(manifest, app)
  raise ValueError(
    f"No bundle found for dev app {app}; pass the path to its .klso bundle"
  )


def generate_dev_defaults(spec: AppSpec, ctx: KelsoCtx) -> None:
  store = dev_store(spec.app, ctx)
  for name, config in spec.config.items():
    if config.default is None or store.has_config(name):
      continue
    try:
      value = generate_secret(config.default) if config.secret else config.default
      store.set_config(name, config.secret, value)
    except SecretGenerationError as e:
      logger.error(f"{name}: {e}")


def dev_config_request(spec: AppSpec, ctx: KelsoCtx) -> ConfigRequest:
  store = dev_store(spec.app, ctx)
  fields: list[ConfigField] = []
  for name, config in spec.config.items():
    secret, value = store.get_config(name)
    option = APP_OPTIONS.get(name)
    fields.append(
      ConfigField(
        name=name,
        value=None if config.secret else value,
        default=config.default if config.has_default() else None,
        secret=config.secret,
        secret_set=bool(secret) and value is not None,
        desc=config.desc or "",
        section=config.section,
        required=not (config.secret and config.default is not None),
        choices=option.choices if option else None,
        labels=option.labels if option else (),
      )
    )

  binds = store.list_binds()
  tags = sorted(ctx.config.host_volumes)
  hint = f"local path, or host volume: {', '.join(tags)}" if tags else "local path"
  for name, volume in spec.volumes.items():
    if volume.kind != "host":
      continue
    base = volume.desc or f"Host volume that holds {name}"
    fields.append(
      ConfigField(
        name=f"{VOLUME_PREFIX}{name}",
        value=binds.get(name),
        desc=f"{base} ({hint})",
      )
    )

  host = spec.network_mode == "host"
  fields.append(
    ConfigField(
      name=NETWORK_FIELD,
      value=store.get_network_mode() or spec.network_mode,
      default=spec.network_mode,
      desc=f"Override the manifest's network mode, {spec.network_mode}",
      section="option",
      required=False,
      choices=("host",) if host else tuple(m for m in NETWORK_MODES if m != "host"),
    )
  )
  return ConfigRequest(
    title=str(spec.app),
    fields=tuple(fields),
    note=spec.description,
    config_title="Dev config",
  )


def apply_dev_config(
  spec: AppSpec, response: ConfigResponse, ctx: KelsoCtx
) -> list[str]:
  request = dev_config_request(spec, ctx)
  errors = request.validate(response.values)
  if errors:
    raise ValueError("; ".join(errors))

  store = dev_store(spec.app, ctx)
  changed = [
    (name, value)
    for name, value in response.values.items()
    if (field := request.field(name)) is not None
    and field.value != value
    and not (field.value is None and value == field.default)
  ]
  for name, value in changed:
    if name.startswith(VOLUME_PREFIX):
      _bind_dev_host_volume(spec, name.removeprefix(VOLUME_PREFIX), value, store, ctx)
    elif name == NETWORK_FIELD:
      _set_dev_network(spec, value, store)
    else:
      config = spec.config[name]
      if not value:
        raise ValueError(f"Empty value for config {name!r}")
      validate_option(name, value)
      store.set_config(name, config.secret, value)
  return [name for name, _ in changed]


def _bind_dev_host_volume(
  spec: AppSpec, volname: str, raw: str, store: AppStore, ctx: KelsoCtx
) -> None:
  volume = spec.volumes.get(volname)
  if volume is None or volume.kind != "host":
    raise ValueError(f"{spec.app}: no host volume {volname!r}")
  host_vol = ctx.config.host_volumes.get(raw)
  if host_vol is not None:
    if host_vol.readonly and not volume.readonly:
      raise ValueError(
        f"volume {volname}: host volume {raw!r} is readonly, but {volname} is writable"
      )
    if not host_vol.path.exists():
      raise ValueError(
        f"volume {volname}: host volume {raw!r} path does not exist: {host_vol.path}"
      )
    if host_vol.require_mount and not host_vol.path.is_mount():
      raise ValueError(
        f"volume {volname}: host volume {raw!r} is not mounted at {host_vol.path}"
      )
    store.set_bind(volname, raw)
    return

  path = Path(raw).expanduser().resolve()
  if not path.exists():
    raise ValueError(
      f"volume {volname}: path does not exist: {path}. "
      f"Create it, or pass a configured host volume tag."
    )
  store.set_bind(volname, str(path))


def _set_dev_network(spec: AppSpec, mode: str | None, store: AppStore) -> None:
  if mode is not None and mode not in NETWORK_MODES:
    choices = ", ".join(m for m in NETWORK_MODES if m != "host")
    raise ValueError(f"network mode {mode!r} is not one of {choices}, or default")
  if "host" in (mode, spec.network_mode) and mode not in (None, spec.network_mode):
    raise ValueError(
      f"{spec.app}: host networking can't be switched to or from; "
      f"it is the manifest's to choose"
    )
  store.set_network_mode(None if mode == spec.network_mode else mode)


def _port_is_free(port: int, proto: str) -> bool:
  kind = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
  with socket.socket(socket.AF_INET, kind) as probe:
    try:
      probe.bind(("127.0.0.1", port))
      return True
    except OSError:
      return False


def _pick_free_port(proto: str, reserved: set[int]) -> int:
  kind = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
  for _ in range(_PORT_TRIES):
    with socket.socket(socket.AF_INET, kind) as probe:
      probe.bind(("127.0.0.1", 0))
      port = int(probe.getsockname()[1])
    if port not in reserved:
      return port
  raise RuntimeError("Could not find a free local host port for dev mode")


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


def _allocate_dev_ports(
  spec: AppSpec, store: AppStore, ctx: KelsoCtx, *, running: bool
) -> tuple[dict[str, AssignedRoute], dict[str, AssignedPort]]:
  if spec.network_mode == "host":
    return {}, {}

  saved = store.get_meta("dev_ports")
  prior: dict[str, int] = (
    {k: int(v) for k, v in saved.items()} if isinstance(saved, dict) else {}
  )
  reserved = _prod_ports(ctx)
  reserved |= {r.host_port for r in spec.routes.values() if not r.needs_allocation}
  reserved |= {p.host_port for p in spec.ports.values() if not p.needs_allocation}

  _, sub_val = store.get_config("subdomain")
  app_subdomain = sub_val or spec.config["subdomain"].default or str(spec.app)

  chosen: dict[str, int] = {}
  routes: dict[str, AssignedRoute] = {}
  for name, route in spec.routes.items():
    if not route.needs_allocation:
      port = route.host_port
    else:
      prev = prior.get(name)
      if prev and prev not in reserved and (running or _port_is_free(prev, "tcp")):
        port = prev
      else:
        port = _pick_free_port("tcp", reserved)
      reserved.add(port)
    chosen[name] = port
    routes[name] = AssignedRoute(
      name=name,
      subdomain=route.subdomain(app_subdomain),
      run_unit_name=route.run_unit_name,
      host_port=port,
      container_port=route.container_port,
      scheme=route.scheme,
      providers=(),
    )

  ports: dict[str, AssignedPort] = {}
  for name, port_spec in spec.ports.items():
    if not port_spec.needs_allocation:
      host_port = port_spec.host_port
    else:
      prev = prior.get(name)
      if (
        prev
        and prev not in reserved
        and (running or _port_is_free(prev, port_spec.proto))
      ):
        host_port = prev
      else:
        host_port = _pick_free_port(port_spec.proto, reserved)
      reserved.add(host_port)
    chosen[name] = host_port
    ports[name] = AssignedPort(
      name=name,
      run_unit_name=port_spec.run_unit_name,
      host_port=host_port,
      container_port=port_spec.container_port,
      proto=port_spec.proto,
    )

  store.set_meta("dev_ports", chosen)
  return routes, ports


def _allocate_dev_subnet(
  app: AppID, mode: str, store: AppStore, ctx: KelsoCtx
) -> str | None:
  if mode not in PROXIED_MODES:
    return None
  saved = store.get_meta("dev_subnet")
  if isinstance(saved, str) and saved:
    return saved
  taken: set[str] = set()
  if ctx.config.kelsodb_path.is_file():
    for prod_app in ctx.kelso_db.app_ids():
      if net := ctx.kelso_db.get_subnet(prod_app):
        taken.add(net)
  if ctx.config.dev_root.is_dir():
    for entry in ctx.config.dev_root.iterdir():
      cfg = entry / "config.logtab"
      if entry.name == str(app) or not cfg.is_file():
        continue
      other = AppStore.from_path(cfg, DevCryptoEngine()).get_meta("dev_subnet")
      if isinstance(other, str) and other:
        taken.add(other)
  for candidate in kproxy.subnets(DEV_SUBNET_POOL):
    if str(candidate) not in taken:
      store.set_meta("dev_subnet", str(candidate))
      return str(candidate)
  raise ValueError(
    f"No free dev subnets left in {DEV_SUBNET_POOL}; clear unused dev apps "
    "with `kelso dev clear <app>`"
  )


def _dev_config_values(
  spec: AppSpec, store: AppStore, issues: list[ConfigIssue]
) -> dict[str, ConfigValue]:
  result: dict[str, ConfigValue] = {}
  for name, config in spec.config.items():
    _, value = store.get_config(name)
    if value is not None:
      resolved = value
    elif config.has_default():
      resolved = config.default
    else:
      resolved = None
      issues.append(
        ConfigIssue(
          f"config {name} is unset and no default specified",
          f"Set with `kelso dev config {spec.app} {name}=<value>`",
        )
      )
    result[name] = ConfigValue(config, resolved)
  return result


def _dev_volume_links(
  spec: AppSpec,
  source: Path,
  dev_dir: Path,
  store: AppStore,
  issues: list[ConfigIssue],
  ctx: KelsoCtx,
) -> tuple[dict[str, VolumeLink], dict[str, Path]]:
  binds = store.list_binds()
  links: dict[str, VolumeLink] = {}
  source_mounts: dict[str, Path] = {}
  for name, volume in spec.volumes.items():
    dest = dev_dir / volume.run_rel_path
    if volume.kind == "app":
      rel = volume.src or name
      if source.is_dir():
        target = source / rel
        if not target.exists():
          issues.append(
            ConfigIssue(
              f"volume {name}: {target} does not exist",
              "Add it to the bundle, or fix the volume's src",
              load_blocking=True,
            )
          )
          continue
        links[name] = VolumeLink(target, target, dest, mkdir=False)
        source_mounts[name] = target
      else:
        src_path = dev_dir / "app_bundle" / rel
        links[name] = VolumeLink(
          src_path, Path("../../app_bundle") / rel, dest, mkdir=False
        )
    elif volume.kind == "host":
      bound = binds.get(name)
      if bound is None:
        issues.append(
          ConfigIssue(
            f"volume {name}: not bound to a host volume or local path",
            f"Bind with `kelso dev config {spec.app} volume.{name}=<path>`",
          )
        )
        continue
      host_vol = ctx.config.host_volumes.get(bound)
      if host_vol is not None:
        if host_vol.readonly and not volume.readonly:
          issues.append(
            ConfigIssue(
              f"volume {name}: host volume {bound!r} is readonly, "
              f"but {name} is writable",
              f"Bind to a writable path with `kelso dev config {spec.app} "
              f"volume.{name}=<path>`",
            )
          )
          continue
        if not host_vol.path.exists():
          issues.append(
            ConfigIssue(
              f"volume {name}: host volume {bound!r} does not exist: {host_vol.path}",
              f"Re-bind with `kelso dev config {spec.app} volume.{name}=<path>`",
            )
          )
          continue
        if host_vol.require_mount and not host_vol.path.is_mount():
          issues.append(
            ConfigIssue(
              f"volume {name}: host volume {bound!r} is not mounted at {host_vol.path}",
              f"Mount it, or bind a local path with `kelso dev config {spec.app} "
              f"volume.{name}=<path>`",
            )
          )
          continue
        target = host_vol.path
      else:
        target = Path(bound).expanduser().resolve()
        if not target.exists():
          issues.append(
            ConfigIssue(
              f"volume {name}: bound path does not exist: {target}",
              f"Create it, or re-bind with `kelso dev config {spec.app} "
              f"volume.{name}=<path>`",
            )
          )
          continue
      links[name] = VolumeLink(target, target, dest, mkdir=False)
    else:
      # Managed dev volumes live directly inside var/dev/<app>/volumes/<kind>/<name>.
      links[name] = VolumeLink(dest, dest, dest, mkdir=True)
  return links, source_mounts


def _dev_restricted(
  spec: AppSpec,
  mode: str,
  store: AppStore,
  issues: list[ConfigIssue],
  ctx: KelsoCtx,
  forwards: Mapping[str, str],
  routes: Mapping[str, AssignedRoute],
  ports: Mapping[str, AssignedPort],
) -> Restricted | None:
  if mode not in PROXIED_MODES:
    return None
  subnet = _allocate_dev_subnet(spec.app, mode, store, ctx)
  source = kproxy.source_dir()
  if source is None:
    issues.append(
      ConfigIssue(
        f"network mode {mode!r}: kproxy's source is missing from this kelso",
        "Reinstall kelso",
        load_blocking=True,
      )
    )
    return None
  assert subnet is not None
  from kelso.lib.connections import WebConnection, network_connections

  hosts = [
    host
    for entry in network_connections(spec.connections).values()
    if isinstance(entry, WebConnection)
    for host in entry.hosts
  ]
  decided = store.list_hosts()
  hosts += [name for name, verdict in decided.items() if verdict == "allow"]
  rules = kproxy.rules_text(
    hosts,
    forwards,
    _ingress(routes, ports),
    default=PROXIED_MODES[mode],
    denied=[name for name, verdict in decided.items() if verdict == "deny"],
  )
  return Restricted(subnet, source, rules, dict(forwards))


def _rebuild_dev_volumes(spec: AppSpec, run_data: AppRunData, dev_dir: Path) -> None:
  volumes_root = dev_dir / "volumes"
  for kind in ("app", "host"):
    link_dir = volumes_root / kind
    if link_dir.exists():
      shutil.rmtree(link_dir)

  for name, link in run_data.volume_links.items():
    if link.mkdir:
      _make_shared_dirs(volumes_root / spec.volumes[name].kind, link.source)
    else:
      if not link.source.exists():
        raise ValueError(f"volume {name} source does not exist: {link.source}")
      _make_link(link.destination, link.target)

  _make_nested_mountpoints(spec, run_data)


def _make_dev_compose(
  spec: AppSpec, run_data: AppRunData, source: Path
) -> dict[str, Any]:
  compose = make_compose_dict(spec, run_data)
  compose["name"] = dev_project_name(spec.app)
  for service in compose["services"].values():
    service["restart"] = "no"
    labels = service.setdefault("labels", {})
    labels[KELSO_DEV_LABEL] = "true"
    labels[KELSO_DEV_SOURCE_LABEL] = str(source)
  return compose


def prepare_dev(source: Path, ctx: KelsoCtx) -> DevPlan:
  bundle = load_bundle(source)
  app = bundle.app_id
  dev_dir = ctx.config.dev_app_path(app)
  dev_dir.mkdir(parents=True, exist_ok=True)
  dev_dir.chmod(0o700)

  if not source.is_dir():
    extracted = dev_dir / "app_bundle"
    if extracted.exists():
      shutil.rmtree(extracted)
    bundle.extract_to(extracted)
    spec = AppSpec.from_file(extracted / "manifest.toml", app)
  else:
    spec = bundle.app_spec()

  generate_dev_defaults(spec, ctx)
  store = dev_store(app, ctx)
  store.set_meta("source", str(source))

  issues: list[ConfigIssue] = []
  config_values = _dev_config_values(spec, store, issues)
  running = any(
    u.state.lower() == "running" for u in load_dev_run_unit_status().get(app, ())
  )
  routes, ports = _allocate_dev_ports(spec, store, ctx, running=running)
  volume_links, source_mounts = _dev_volume_links(
    spec, source, dev_dir, store, issues, ctx
  )
  mode = store.get_network_mode() or spec.network_mode
  addresses = _http_addresses(spec, issues, config_values)
  restricted = _dev_restricted(spec, mode, store, issues, ctx, addresses, routes, ports)

  _, sub_val = store.get_config("subdomain")
  subdomain = sub_val or spec.config["subdomain"].default
  app_domain = f"{subdomain}.{PLACEHOLDER_DOMAIN}" if subdomain else None

  run_data = AppRunData(
    app=app,
    run_path=dev_dir,
    app_domain=app_domain,
    volume_links=volume_links,
    config_values=config_values,
    routes=routes,
    route_urls=_route_urls(
      routes, ctx.config, host_network=spec.network_mode == "host"
    ),
    ports=ports,
    host_mounts=_host_mounts(),
    connections=_load_connections(spec, mode, addresses, issues, ctx),
    issues=tuple(issues),
    network_mode=mode,
    restricted=restricted,
    route_bind=None,
  )
  if run_data.start_blockers:
    raise ValueError("\n".join(recovery_lines(app, run_data.start_blockers)))

  _rebuild_dev_volumes(spec, run_data, dev_dir)
  if run_data.restricted is None:
    shutil.rmtree(dev_dir / kproxy.KPROXY_RUN_DIR, ignore_errors=True)
  else:
    write_kproxy_rules(run_data)
  with open(dev_dir / "compose.yml", "w") as f:
    yaml.safe_dump(_make_dev_compose(spec, run_data, source), f, sort_keys=False)

  return DevPlan(
    app_id=app,
    dev_dir=dev_dir,
    source=source,
    mounts=source_mounts,
    spec=spec,
    run_data=run_data,
  )


def _compose_down(dev_dir: Path, app: AppID) -> None:
  try:
    if (dev_dir / "compose.yml").is_file():
      docker_run_command(
        ["compose", "down"],
        cwd=dev_dir,
        json_output=False,
        check=True,
        env=blank_env(dev_dir),
      )
    else:
      docker_run_command(
        ["compose", "-p", dev_project_name(app), "down"],
        json_output=False,
        check=True,
      )
  except DockerError as e:
    logger.error("dev: leaving containers behind, `compose down` failed: %s", e)


def dev_start(
  plan: DevPlan,
  ctx: KelsoCtx,
  *,
  foreground: bool = False,
  wait: float = DEFAULT_WAIT,
) -> int:
  if plan.run_data.restricted is not None:
    major = server_major()
    if major is None:
      raise RuntimeError("Unable to communicate with the docker daemon. Is it running?")
    if problem := kproxy.docker_too_old(major):
      raise RuntimeError(
        f"{plan.app_id} runs behind kproxy ({plan.run_data.network_mode}), "
        f"and {problem}"
      )
    if not image_exists(kproxy.image_tag(plan.run_data.restricted.source)):
      logger.info(
        "Building kproxy, the proxy apps behind kproxy reach the network through. "
        "This happens once per kelso version and takes about a minute."
      )

  env = {**blank_env(plan.dev_dir), **plan.run_data.config_env()}
  if foreground:
    try:
      result = docker_run_command(
        ["compose", "up"],
        cwd=plan.dev_dir,
        json_output=False,
        check=False,
        env=env,
      )
    finally:
      _compose_down(plan.dev_dir, plan.app_id)
    return result.returncode

  try:
    docker_run_command(
      ["compose", "up", "-d", "--remove-orphans"],
      cwd=plan.dev_dir,
      json_output=False,
      check=True,
      env=env,
    )
  except DockerError as e:
    raise ValueError(str(e)) from e

  ensure_ready(
    plan.app_id,
    wait=wait,
    loader=load_dev_run_unit_status,
    logs_cmd=f"kelso dev logs {plan.app_id}",
  )
  return 0


def dev_last_run(app: AppID, ctx: KelsoCtx) -> dict[str, Any] | None:
  path = ctx.config.dev_app_path(app) / kproxy.KPROXY_RUN_DIR / kproxy.STATS_FILE
  try:
    return json.loads(path.read_text())
  except (OSError, ValueError):
    return None


def dev_stop(app: AppID, source: Path | None, ctx: KelsoCtx) -> DevStopResult:
  dev_dir = ctx.config.dev_app_path(app)
  _compose_down(dev_dir, app)

  spec: AppSpec | None = None
  try:
    spec = dev_spec_for(app, source, ctx)
  except ValueError:
    pass

  decided: dict[str, str] = {}
  mode = spec.network_mode if spec is not None else "open"
  if (dev_dir / "config.logtab").is_file():
    store = dev_store(app, ctx)
    decided = store.list_hosts()
    mode = store.get_network_mode() or mode

  return DevStopResult(
    app_id=app,
    spec=spec,
    last_run=dev_last_run(app, ctx),
    decided=decided,
    network_mode=mode,
  )


def dev_logs(app: AppID, extra_args: list[str], ctx: KelsoCtx) -> None:
  dev_dir = ctx.config.dev_app_path(app)
  if not (dev_dir / "compose.yml").is_file():
    raise ValueError(
      f"Dev app {app} has no compose file at {dev_dir}; start it with `kelso dev start`"
    )
  docker_run_command(
    ["compose", "logs", *(extra_args or [])],
    cwd=dev_dir,
    json_output=False,
    check=True,
    env=blank_env(dev_dir),
  )


def dev_is_running(app: AppID) -> bool:
  return any(
    u.state.lower() == "running" for u in load_dev_run_unit_status().get(app, ())
  )


def dev_clear(app: AppID, ctx: KelsoCtx) -> bool:
  dev_dir = ctx.config.dev_app_path(app)
  if not dev_dir.exists():
    return False
  volumes_root = dev_dir / "volumes"
  for kind in ("app", "host"):
    link_dir = volumes_root / kind
    if link_dir.exists():
      shutil.rmtree(link_dir)
  managed = [
    volumes_root / kind for kind in VOLUME_KINDS if (volumes_root / kind).exists()
  ]
  if managed:
    targets = " ".join(shlex.quote(str(p.resolve())) for p in managed)
    run_as_root(f"remove dev volumes of {app}", f"rm -rf -- {targets}", [volumes_root])
  shutil.rmtree(dev_dir)
  return True
