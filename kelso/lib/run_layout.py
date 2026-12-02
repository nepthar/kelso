import re
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from logging import getLogger
from pathlib import Path
from typing import Any, Literal

import yaml

from kelso.lib import kproxy
from kelso.lib.apps import AppID
from kelso.lib.config import (
  NONE_ROUTE_PROVIDER_TAG,
  Config,
  RouteAddress,
  RouteAddressError,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import (
  CONN_KEY_PREFIX,
  PROXIED_MODES,
  HttpConnection,
  MountConnection,
  WebConnection,
  guest_path,
  network_connections,
)
from kelso.lib.spec import (
  KELSO_SUBDOMAIN_LABEL,
  PRIMARY_ROUTE_NAME,
  AppCommand,
  AppConfig,
  AppRunUnit,
  AppSpec,
)
from kelso.lib.store import AppStore
from kelso.lib.util import (
  KLSO_KEY_PREFIX,
  PUBLIC_ROUTE_SCHEME,
  ROUTE_KEY_PREFIX,
  EnvTemplate,
)

logger = getLogger("kelso.run_layout")

# The host clock, bind-mounted into every container.
LOCALTIME_PATH = "/etc/localtime"
PROD_CONFIG_CMD = "kelso config"
# Often while a container starts, so `kelso up` hears quickly; rarely after.
HEALTHCHECK_TIMING = {"interval": "60s", "start_period": "2m", "start_interval": "5s"}
SECRET_SHOWN = "<secret>"
# Blocks setuid escalation inside a container; images that sudo at runtime need
# `security_opt` of their own in [run.<unit>.compose].
SECURITY_OPT = ["no-new-privileges:true"]


def _project_name(app_id: str) -> str:
  return re.sub(r"[^a-z0-9_-]", "_", app_id.lower())


def _mount(source: str, guest_path: str, *, readonly: bool) -> dict[str, Any]:
  mount: dict[str, Any] = {"type": "bind", "source": source, "target": guest_path}
  if readonly:
    mount["read_only"] = True
  mount["bind"] = {"create_host_path": False}
  return mount


def unit_commands(spec: AppSpec, unit_name: str) -> list[AppCommand]:
  return [c for _, c in sorted(spec.commands.items()) if c.run_unit == unit_name]


def command_argv(
  unit: AppRunUnit, command: AppCommand, args: Sequence[str]
) -> list[str]:
  return [*unit.shell, f'{command.cmd} "$@"', command.name, *args]


def _published(
  host_port: int, container_port: int, proto: str, binds: tuple[str, ...]
) -> list[str]:
  published = f"{host_port}:{container_port}" + ("/udp" if proto == "udp" else "")
  return [
    f"[{ip}]:{published}" if ":" in ip else f"{ip}:{published}" for ip in binds
  ] or [published]


def address_on_host(address: str) -> bool:
  family = socket.AF_INET6 if ":" in address else socket.AF_INET
  with socket.socket(family, socket.SOCK_STREAM) as probe:
    try:
      probe.bind((address, 0))
    except OSError:
      return False
  return True


@dataclass(frozen=True)
class ConfigIssue:
  problem: str
  fix: str | None
  load_blocking: bool = False
  # True when loading repairs this itself, as it does an unallocated route.
  self_healing: bool = False


def _issue(issues: list[ConfigIssue], problem: str, fix: str | None, **kw) -> None:
  issues.append(ConfigIssue(problem, fix, **kw))


@dataclass(frozen=True)
class ResolvedConnection:
  # None, with an empty guest path, for a network connection: nothing is mounted.
  host_path: Path | None
  guest_path: str
  # What `${conn.<name>.<property>}` resolves to.
  properties: Mapping[str, str]


@dataclass(frozen=True)
class VolumeLink:
  source: Path
  target: Path
  destination: Path
  mkdir: bool


@dataclass(frozen=True)
class ConfigValue:
  config: AppConfig
  value: str | None


@dataclass(frozen=True)
class AssignedRoute:
  name: str
  subdomain: str
  run_unit_name: str
  host_port: int
  container_port: int
  scheme: Literal["http", "https"]
  # The route provider tags it was loaded with, primary first: what start
  # publishes to and what a reload or removal unpublishes from, whatever the
  # assignment says now. Empty when it is published nowhere.
  providers: tuple[str, ...] = ()

  @property
  def primary_provider(self) -> str:
    return self.providers[0] if self.providers else NONE_ROUTE_PROVIDER_TAG

  def record(self) -> dict[str, Any]:
    return {**self.__dict__, "providers": list(self.providers)}

  @classmethod
  def from_record(cls, entry: Mapping[str, Any]) -> "AssignedRoute":
    return cls(**{**entry, "providers": tuple(entry.get("providers", ()))})


@dataclass(frozen=True)
class AssignedPort:
  name: str
  run_unit_name: str
  host_port: int
  container_port: int
  proto: Literal["tcp", "udp"]

  def record(self) -> dict[str, Any]:
    return dict(self.__dict__)


@dataclass(frozen=True)
class Restricted:
  subnet: str
  # What kproxy's image is built from.
  source: Path
  rules: str
  # Each http connection's address as config fills it in, where it can.
  forwards: Mapping[str, str]


@dataclass(frozen=True)
class AppRunData:
  app: AppID
  run_path: Path
  app_domain: str | None
  volume_links: Mapping[str, VolumeLink]
  config_values: Mapping[str, ConfigValue]
  routes: Mapping[str, AssignedRoute]
  # URL of each route by name; what `${routes.<name>}` resolves to.
  route_urls: Mapping[str, str]
  host_mounts: tuple[dict[str, Any], ...]
  issues: tuple[ConfigIssue, ...]
  # The manifest's network_mode, or the operator's `--network` over it.
  network_mode: str
  ports: Mapping[str, AssignedPort] = field(default_factory=dict)
  connections: Mapping[str, ResolvedConnection] = field(default_factory=dict)
  # None for an app that isn't behind kproxy, or one that can't be yet: see `issues`.
  restricted: "Restricted | None" = None
  route_binds: tuple[str, ...] = ()
  port_binds: tuple[str, ...] = ()

  @property
  def load_blockers(self) -> tuple[ConfigIssue, ...]:
    return tuple(issue for issue in self.issues if issue.load_blocking)

  @property
  def start_blockers(self) -> tuple[ConfigIssue, ...]:
    return tuple(issue for issue in self.issues if not issue.self_healing)

  def config_env(self) -> dict[str, str]:
    env = {c.config.env_name(): c.value or "" for c in self.config_values.values()}
    if self.restricted is not None:
      env[kproxy.RULES_ENV] = kproxy.rules_digest(self.restricted.rules)
    return env


def _load_config_values(
  spec: AppSpec, store: AppStore, issues: list[ConfigIssue], config_cmd: str
) -> dict[str, ConfigValue]:
  result = {}
  for name, config in spec.config.items():
    is_secret, value = store.get_config(name)
    set_it = f"`{config_cmd} {spec.app} {name}="
    if value is not None and is_secret != config.secret:
      value = None
      _issue(
        issues,
        f"config {name} expected secret={config.secret}, but found secret={is_secret}",
        f"Overwrite existing value with {set_it}...`",
      )
    elif value is None and config.has_default():
      value = config.default
    elif value is None:
      # Kelso cannot invent one, secret or not: this is the operator's to supply.
      _issue(
        issues,
        f"config {name} is unset and no default specified",
        f"Set with {set_it}{'-' if config.secret else '<value>'}`",
      )
    result[name] = ConfigValue(config, value)
  return result


def _load_connections(
  spec: AppSpec,
  mode: str,
  addresses: Mapping[str, str],
  issues: list[ConfigIssue],
  config: Config,
) -> dict[str, ResolvedConnection]:
  resolved = {}
  for name, conn in spec.connections.items():
    if not isinstance(conn, MountConnection):
      properties = {}
      if isinstance(conn, HttpConnection):
        # Without kproxy nothing answers the name, so the app gets the address.
        reached = name if mode in PROXIED_MODES else addresses.get(name, "")
        properties = conn.properties(reached)
      resolved[name] = ResolvedConnection(None, "", properties)
      continue
    kind = conn.kind
    host_path = kind.host_path(config)
    if not host_path.exists():
      _issue(
        issues,
        f"connection {name}: {kind.name} needs {host_path}, which does not exist",
        f"Make {host_path} available on this machine, or drop the connection",
        load_blocking=True,
      )
      continue
    mounted = guest_path(name)
    properties = kind.properties(config, mounted)
    resolved[name] = ResolvedConnection(host_path, mounted, properties)
  return resolved


def _host_volume_paths(
  spec: AppSpec, binds: Mapping[str, str], config: Config, issues: list[ConfigIssue]
) -> dict[str, Path]:
  paths = {}
  for name, volume in spec.volumes.items():
    if volume.kind != "host":
      continue
    bind_cmd = f"`kelso config {spec.app} volume.{name}=<host_volume>`"
    tag = binds.get(name)
    host_vol = config.host_volumes.get(tag) if tag else None
    path = host_vol.path if host_vol else None
    blocking = False
    if tag is None:
      problem, fix = "not bound to a host volume", f"Bind with {bind_cmd}"
    elif host_vol is None:
      known = ", ".join(sorted(config.host_volumes)) or "(none)"
      problem = f"bound to unknown host volume {tag!r}"
      fix = (
        f"Add [host_volume.{tag}] to config.toml, or re-bind with {bind_cmd}. "
        f"Known host volumes: {known}"
      )
    elif host_vol.readonly and not volume.readonly:
      problem = f"host volume {tag!r} is readonly, but the app volume is writable"
      fix = f"Declare {name} with readonly = true, or use a writable host volume"
    elif not path.exists():
      # Docker would create an empty directory at a missing bind source.
      # Files are allowed — a host volume may be a single file.
      problem, blocking = f"host volume {tag!r} path does not exist: {path}", True
      fix = f"Make {path} available again, or re-bind with {bind_cmd}"
    elif host_vol.require_mount and not path.is_mount():
      problem, blocking = f"host volume {tag!r} is not mounted at {path}", True
      fix = f"Mount the share at {path}, or clear require_mount on [host_volume.{tag}]"
    else:
      paths[name] = path
      continue
    _issue(issues, f"volume {name}: {problem}", fix, load_blocking=blocking)
  return paths


def volume_links(
  spec: AppSpec,
  host_paths: Mapping[str, Path],
  run_path: Path,
  data_roots: Mapping[str, Path],
  issues: list[ConfigIssue],
  *,
  app_root: Path | None = None,
) -> dict[str, VolumeLink]:
  links = {}
  for name, volume in spec.volumes.items():
    destination = run_path / volume.run_rel_path
    if volume.kind == "host":
      if (target := host_paths.get(name)) is not None:
        links[name] = VolumeLink(target, target, destination, mkdir=False)
    elif volume.kind == "app":
      src = volume.src or name
      if app_root is None:
        source, target = run_path / "app_bundle" / src, Path("../../app_bundle") / src
      else:
        source = target = app_root / src
      if source.exists():
        links[name] = VolumeLink(source, target, destination, mkdir=False)
      else:
        fix = "Add it to the bundle, or fix the volume's src"
        _issue(issues, f"volume {name}: {source} does not exist", fix)
    elif (root := data_roots.get(volume.kind)) is not None:
      links[name] = VolumeLink(root / name, root / name, destination, mkdir=True)
  return links


def _load_volume_links(
  spec: AppSpec, issues: list[ConfigIssue], ctx: KelsoCtx
) -> dict[str, VolumeLink]:
  config = ctx.config
  data_roots = {}
  for kind, root in config.volume_roots.items():
    dangling = config.dangling_volume_root(kind)
    if dangling is None:
      data_roots[kind] = root / spec.app
      continue
    for name in (n for n, volume in spec.volumes.items() if volume.kind == kind):
      _issue(
        issues,
        f"volume {name}: {root} links to {dangling}, which does not exist",
        f"Mount what should be at {dangling}, or re-point {root}",
        load_blocking=True,
      )
  binds = ctx.app_store(spec.app).list_binds()
  host_paths = _host_volume_paths(spec, binds, config, issues)
  return volume_links(spec, host_paths, config.run_root / spec.app, data_roots, issues)


def route_host_port(
  spec: AppSpec, name: str, assigned: AssignedRoute | None
) -> int | None:
  """The host port route `name` answers on, if it has one."""
  if spec.network_mode == "host":
    # Host networking maps nothing, so the container port is the host port.
    return spec.routes[name].container_port
  if assigned is not None and assigned.host_port > 0:
    return assigned.host_port
  return None


def loaded_routes(app: AppID | str, ctx: KelsoCtx) -> dict[str, AssignedRoute]:
  return {
    name: AssignedRoute.from_record(entry)
    for name, entry in ctx.kelso_db.list_routes(str(app)).items()
  }


def _load_routes(
  spec: AppSpec, issues: list[ConfigIssue], ctx: KelsoCtx
) -> dict[str, AssignedRoute]:
  found = loaded_routes(spec.app, ctx)
  reload_fix = f"Reload it with `kelso load {spec.app}`"

  def healing(name: str, problem: str) -> None:
    _issue(issues, f"route {name}: {problem}", reload_fix, self_healing=True)

  for name in sorted(spec.routes.keys() - found.keys()):
    healing(name, "declared but not allocated")
  for name in sorted(found.keys() - spec.routes.keys()):
    healing(name, "allocated but not in the manifest")
  loaded = {}
  for name, have in found.items():
    want = spec.routes.get(name)
    if want is None:
      continue
    compared = [
      ("name", want.route_name, have.name),
      ("run unit", want.run_unit_name, have.run_unit_name),
      ("host port", want.host_port, have.host_port),
      ("container port", want.container_port, have.container_port),
      ("scheme", want.scheme, have.scheme),
    ]
    for what, declared, assigned in compared:
      if what == "host port" and want.needs_allocation:
        if assigned == -1:
          healing(name, "host port not allocated")
      elif declared != assigned:
        healing(name, f"{what} mismatch: manifest={declared} config={assigned}")
    loaded[name] = have
  return loaded


def _load_ports(
  spec: AppSpec, issues: list[ConfigIssue], ctx: KelsoCtx
) -> dict[str, AssignedPort]:
  recorded = ctx.kelso_db.list_ports(str(spec.app)).items()
  found = {name: AssignedPort(**entry) for name, entry in recorded}
  loaded = {}
  for name in sorted(set(spec.ports) | set(found)):
    want, have = spec.ports.get(name), found.get(name)
    if (
      want is not None
      and have is not None
      and (want.run_unit_name, want.container_port, want.proto)
      == (have.run_unit_name, have.container_port, have.proto)
      and (want.needs_allocation or want.host_port == have.host_port)
    ):
      loaded[name] = have
      continue
    _issue(
      issues,
      f"port {name}: the manifest and what was loaded differ",
      f"Reload it with `kelso load {spec.app}`",
      self_healing=True,
    )
  return loaded


def _host_mounts() -> tuple[dict[str, Any], ...]:
  if not Path(LOCALTIME_PATH).exists():
    return ()
  return (_mount(LOCALTIME_PATH, LOCALTIME_PATH, readonly=True),)


def _route_urls(
  routes: Mapping[str, AssignedRoute],
  config: Config,
  *,
  host_network: bool = False,
  link_address: str | None = None,
) -> dict[str, str]:
  urls: dict[str, str] = {}
  for name, route in routes.items():
    port = route.container_port if host_network else route.host_port
    if not route.providers and port > 0:
      urls[name] = f"{route.scheme}://{link_address or config.link_address}:{port}"
    elif route.subdomain:
      domain = config.provider_domain(route.primary_provider)
      urls[name] = f"{PUBLIC_ROUTE_SCHEME}://{route.subdomain}.{domain}"
  return urls


def provider_route_urls(route: AssignedRoute, config: Config) -> dict[str, str]:
  if not route.subdomain:
    return {}
  return {
    tag: f"{PUBLIC_ROUTE_SCHEME}://{route.subdomain}.{config.provider_domain(tag)}"
    for tag in route.providers
  }


def resolved_subdomain(spec: AppSpec, ctx: KelsoCtx) -> str | None:
  return store_subdomain(spec, ctx.app_store(spec.app))


def store_subdomain(spec: AppSpec, store: AppStore) -> str | None:
  _, value = store.get_config("subdomain")
  return value or spec.config["subdomain"].default


def _env_substitutions(
  spec: AppSpec, run_unit: AppRunUnit, data: AppRunData
) -> dict[str, str]:
  def pairs(items) -> str:
    return ",".join(f"{key}:{value}" for key, value in items)

  volumes = ((name, bound.guest_path) for name, bound in run_unit.volumes.items())
  routes = ((name, data.routes[name].container_port) for name in run_unit.routes)
  ports = ((name, data.ports[name].container_port) for name in run_unit.ports)
  connections = {
    f"{CONN_KEY_PREFIX}{name}.{prop}": value
    for name in run_unit.connections
    if name in data.connections
    for prop, value in data.connections[name].properties.items()
  }
  return {
    **connections,
    **{name: f"${{{cfg.env_name()}}}" for name, cfg in spec.config.items()},
    **{f"{ROUTE_KEY_PREFIX}{name}": url for name, url in data.route_urls.items()},
    f"{KLSO_KEY_PREFIX}domain": data.app_domain or "",
    f"{KLSO_KEY_PREFIX}volumes": pairs(volumes),
    f"{KLSO_KEY_PREFIX}cmd": " ".join(run_unit.command or ()),
    f"{KLSO_KEY_PREFIX}routes": pairs(routes),
    f"{KLSO_KEY_PREFIX}ports": pairs(ports),
  }


def _environment(run_unit: AppRunUnit, substitutions: dict[str, str]) -> dict[str, str]:
  return {
    str(k): EnvTemplate(str(v)).safe_substitute(substitutions)
    for k, v in run_unit.environment.items()
  }


def shown_environment(
  spec: AppSpec, run_unit: AppRunUnit, data: AppRunData
) -> dict[str, str]:
  substitutions = _env_substitutions(spec, run_unit, data)
  for name, config in spec.config.items():
    value = data.config_values.get(name)
    substitutions[name] = (
      SECRET_SHOWN if config.secret else (value and value.value) or ""
    )
  return _environment(run_unit, substitutions)


def make_compose_dict(spec: AppSpec, data: AppRunData) -> dict[str, Any]:
  restricted = data.restricted
  if data.network_mode in PROXIED_MODES and restricted is None:
    raise ValueError(
      f"App {spec.app} runs behind kproxy but has no subnet or kproxy source"
    )

  def published(names, assigned, binds: tuple[str, ...]) -> list[str]:
    return [
      port
      for a in map(assigned.get, names)
      for port in _published(
        a.host_port, a.container_port, getattr(a, "proto", "tcp"), binds
      )
    ]

  services: dict[str, Any] = {}
  for run_name, run_unit in spec.run_units.items():
    service: dict[str, Any] = {"image": run_unit.image, "hostname": run_unit.hostname}
    if run_unit.healthcheck is not None:
      # `$$` is compose's literal dollar; a lone one is a compose variable.
      test = ["CMD", *(arg.replace("$", "$$") for arg in run_unit.healthcheck)]
      service["healthcheck"] = {"test": test, **HEALTHCHECK_TIMING}
    # Only on failure: at boot, kelsod starts apps by start_group, not docker.
    service["restart"] = "on-failure" if run_unit.restart == "yes" else "no"
    # Rotate container logs; dockerd otherwise keeps every byte. Deliberately not a
    # managed key, so a manifest's own `logging` overrides it below.
    options = {"max-size": "10m", "max-file": "3"}
    service["logging"] = {"driver": "json-file", "options": options}
    service["security_opt"] = list(SECURITY_OPT)
    mounts = [
      _mount(bound.volume.run_rel_path, bound.guest_path, readonly=bound.readonly)
      for bound in run_unit.volumes.values()
    ]
    for name in run_unit.connections:
      conn = data.connections.get(name)
      if conn is not None and conn.host_path is not None:
        mounts.append(_mount(str(conn.host_path), conn.guest_path, readonly=False))
    if mounts := [*mounts, *data.host_mounts]:
      service["volumes"] = mounts
    if run_unit.command:
      # `$` is the container's, as in a healthcheck; compose would interpolate it.
      service["command"] = [arg.replace("$", "$$") for arg in run_unit.command]
    if restricted:
      # Routes and ports are published on kproxy, which relays them in.
      service["networks"] = [kproxy.INTERNAL_NETWORK]
      service["dns"] = [kproxy.proxy_address(restricted.subnet)]
    elif run_unit.routes or run_unit.ports:
      service["ports"] = published(
        run_unit.routes, data.routes, data.route_binds
      ) + published(run_unit.ports, data.ports, data.port_binds)
    if spec.network_mode == "host":
      service["network_mode"] = "host"
    labels = {str(k): str(v) for k, v in run_unit.labels.items()}
    if data.app_domain:
      labels[KELSO_SUBDOMAIN_LABEL] = data.app_domain
    if labels:
      service["labels"] = labels
    # The validator has already checked every dotted `${...}`, so the only way one
    # survives unsubstituted is a route that was never allocated.
    substitutions = _env_substitutions(spec, run_unit, data)
    service["environment"] = _environment(run_unit, substitutions)
    # Manifest [run.<unit>.compose] passthrough; the manifest validator
    # guarantees it never shadows a kelso-managed key.
    service.update(run_unit.compose_extra)
    if restricted:
      needs = service.get("depends_on") or {}
      if isinstance(needs, list):
        needs = {name: {"condition": "service_started"} for name in needs}
      healthy = {kproxy.KPROXY_SERVICE: {"condition": "service_healthy"}}
      service["depends_on"] = {**needs, **healthy}
    services[str(run_name)] = service

  compose: dict[str, Any] = {"name": _project_name(str(spec.app)), "services": services}
  if restricted:
    route_ports = {route.host_port for route in data.routes.values()}
    ingress = enumerate(_ingress(data.routes, data.ports))
    services[kproxy.KPROXY_SERVICE] = kproxy.compose_service(
      source=restricted.source,
      subnet=restricted.subnet,
      ports=[
        port
        for i, (_, host_port, _, _, proto) in ingress
        for port in _published(
          host_port,
          kproxy.ingress_port(i),
          proto,
          data.route_binds if host_port in route_ports else data.port_binds,
        )
      ],
    )
    services[kproxy.KPROXY_SERVICE]["security_opt"] = list(SECURITY_OPT)
    compose["networks"] = kproxy.compose_networks(restricted.subnet)
  return compose


def write_compose(spec: AppSpec, run_data: AppRunData, ctx: KelsoCtx) -> None:
  with open(ctx.loaded_paths(spec.app).compose_path, "w") as f:
    yaml.safe_dump(make_compose_dict(spec, run_data), f, sort_keys=False)


def build_run_data(
  spec: AppSpec,
  store: AppStore,
  config: Config,
  *,
  run_path: Path,
  routes: Mapping[str, AssignedRoute],
  ports: Mapping[str, AssignedPort],
  links: Mapping[str, VolumeLink],
  subnet: str | None,
  issues: list[ConfigIssue],
  config_cmd: str,
  route_binds: tuple[str, ...],
  port_binds: tuple[str, ...] = (),
  link_address: str | None = None,
) -> AppRunData:
  config_values = _load_config_values(spec, store, issues, config_cmd)
  mode = store.get_network_mode() or spec.network_mode
  addresses = _http_addresses(spec, issues, config_values, config_cmd)
  restricted = _restricted(spec, mode, subnet, store, issues, addresses, routes, ports)
  connections = _load_connections(spec, mode, addresses, issues, config)
  host_network = spec.network_mode == "host"
  return AppRunData(
    app=spec.app,
    run_path=run_path,
    app_domain=_app_domain(routes, config, store_subdomain(spec, store)),
    volume_links=links,
    config_values=config_values,
    routes=routes,
    route_urls=_route_urls(
      routes, config, host_network=host_network, link_address=link_address
    ),
    ports=ports,
    host_mounts=_host_mounts(),
    connections=connections,
    issues=tuple(issues),
    network_mode=mode,
    restricted=restricted,
    route_binds=route_binds,
    port_binds=port_binds,
  )


def _app_domain(
  routes: Mapping[str, AssignedRoute], config: Config, subdomain: str | None
) -> str | None:
  if subdomain is None:
    return None
  main = routes.get(PRIMARY_ROUTE_NAME)
  return f"{subdomain}.{config.provider_domain(main.primary_provider if main else '')}"


def load_run_data(spec: AppSpec, ctx: KelsoCtx) -> AppRunData:
  issues: list[ConfigIssue] = []
  routes = _load_routes(spec, issues, ctx)
  ports = _load_ports(spec, issues, ctx)
  links = _load_volume_links(spec, issues, ctx)
  subnet = ctx.kelso_db.get_subnet(spec.app)
  if subnet is None and network_mode(spec, ctx) in PROXIED_MODES:
    fix = f"Run `kelso load {spec.app}`"
    _issue(issues, "network: no subnet allocated", fix, self_healing=True)
  return build_run_data(
    spec,
    ctx.app_store(spec.app),
    ctx.config,
    run_path=ctx.loaded_paths(spec.app).run_path,
    routes=routes,
    ports=ports,
    links=links,
    subnet=subnet,
    issues=issues,
    config_cmd=PROD_CONFIG_CMD,
    route_binds=_route_binds(ctx.config.route_address, issues) if routes else (),
  )


def _route_binds(address: RouteAddress, issues: list[ConfigIssue]) -> tuple[str, ...]:
  if not address:
    _issue(
      issues,
      "route_address is unset, so routes cannot be published",
      'Set route_address = "<an IP, or adapters such as eth0>" in config.toml',
    )
    return ()
  fix = "Fix route_address in config.toml, or bring up the network it is on"
  try:
    binds = address.addresses()
  except RouteAddressError as e:
    _issue(issues, f"{e}, so routes cannot be published", fix)
    return ()
  if address.ip and not address_on_host(address.ip):
    _issue(
      issues,
      f"route_address {address.ip} is not an address on this host, so its "
      f"routes cannot be published",
      fix,
    )
  return binds


def moved_route_binds(spec: AppSpec, ctx: KelsoCtx) -> str | None:
  """How a loaded app's route bindings no longer match route_address, if they don't."""
  compose_path = ctx.loaded_paths(spec.app).compose_path
  if not spec.routes or spec.network_mode == "host" or not compose_path.is_file():
    return None
  compose = yaml.safe_load(compose_path.read_text()) or {}
  bound: set[str] = set()
  for service in (compose.get("services") or {}).values():
    for port in service.get("ports") or ():
      parts = str(port).rsplit(":", 2)
      if len(parts) == 3:
        bound.add(parts[0].strip("[]"))
  try:
    current = set(ctx.config.route_address.addresses())
  except RouteAddressError as e:
    return f"{e}, so its routes cannot be republished; fix route_address in config.toml"
  if bound == current:
    return None
  was = ", ".join(sorted(bound)) or "every interface"
  if not current:
    return (
      f"its routes are published on {was}, but route_address is now unset; set "
      f"it in config.toml, then `kelso restart {spec.app}`"
    )
  return (
    f"its routes are published on {was}, but route_address now resolves to "
    f"{', '.join(sorted(current))}; `kelso restart {spec.app}` republishes them"
  )


def network_mode(spec: AppSpec, ctx: KelsoCtx) -> str:
  return ctx.app_store(spec.app).get_network_mode() or spec.network_mode


def _ingress(
  routes: Mapping[str, AssignedRoute], ports: Mapping[str, AssignedPort]
) -> list[tuple[str, int, str, int, str]]:
  both = [(routes, lambda route: "tcp"), (ports, lambda port: port.proto)]
  return sorted(
    (name, a.host_port, a.run_unit_name, a.container_port, proto(a))
    for assigned, proto in both
    for name, a in assigned.items()
  )


def _http_addresses(
  spec: AppSpec,
  issues: list[ConfigIssue],
  config_values: Mapping[str, ConfigValue],
  config_cmd: str,
) -> dict[str, str]:
  config = {name: cv.value for name, cv in config_values.items() if cv.value}
  addresses: dict[str, str] = {}
  for name, entry in network_connections(spec.connections).items():
    if not isinstance(entry, HttpConnection):
      continue
    template = EnvTemplate(entry.address)
    needs = template.get_identifiers()
    # A connection whose config isn't set yet is left out: that config is already
    # an issue, and the app can't start without it.
    if not set(needs) <= config.keys():
      continue
    try:
      addresses[name] = kproxy.forward_target(template.safe_substitute(config))
    except ValueError as e:
      fix = " ".join(f"{ref}=<host:port>" for ref in needs)
      _issue(issues, f"connection {name}: {e}", f"Run `{config_cmd} {spec.app} {fix}`")
  return addresses


def _restricted(
  spec: AppSpec,
  mode: str,
  subnet: str | None,
  store: AppStore,
  issues: list[ConfigIssue],
  forwards: Mapping[str, str],
  routes: Mapping[str, AssignedRoute],
  ports: Mapping[str, AssignedPort],
) -> Restricted | None:
  if mode not in PROXIED_MODES:
    return None
  source = kproxy.source_dir()
  if source is None:
    _issue(
      issues,
      f"network mode {mode!r}: kproxy's source is missing from this kelso",
      "Reinstall kelso",
      load_blocking=True,
    )
  if subnet is None or source is None:
    return None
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
