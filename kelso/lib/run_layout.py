import re
import socket
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from logging import getLogger
from pathlib import Path
from typing import Any, Literal

import yaml

from kelso.lib import kproxy
from kelso.lib.app_config import resolve_config, resolve_value, resolved_network_mode
from kelso.lib.apps import AppID
from kelso.lib.config import NONE_GATEWAY_PROVIDER_TAG, Config
from kelso.lib.connections import (
  CONN_KEY_PREFIX,
  HttpConnection,
  MountConnection,
  guest_path,
  network_connections,
  web_rules,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import PROXIED_MODES, Scheme, SignInEntry
from kelso.lib.options import ALWAYS, DEFAULT_RUN_GROUP
from kelso.lib.route_address import RouteAddress, RouteAddressError
from kelso.lib.spec import (
  KELSO_SUBDOMAIN_LABEL,
  PRIMARY_ROUTE_NAME,
  AppCommand,
  AppConfig,
  AppRoute,
  AppRunUnit,
  AppSpec,
)
from kelso.lib.store import AppStore
from kelso.lib.util import (
  KLSO_KEY_PREFIX,
  PUBLIC_ROUTE_SCHEME,
  ROUTE_KEY_PREFIX,
  EnvTemplate,
  folder_digest,
)

logger = getLogger("kelso.run_layout")

LOCALTIME_PATH = "/etc/localtime"

PROD_CONFIG_CMD = "kelso config"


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


def _env_kvpair(key: str, val: str) -> str:
  return f"{key}:{val}"


def _port_string(
  host_port: int, container_port: int, proto: str = "tcp", host_ip: str | None = None
) -> str:
  published = f"{host_port}:{container_port}"
  if proto == "udp":
    published += "/udp"
  if host_ip is None:
    return published
  return f"[{host_ip}]:{published}" if ":" in host_ip else f"{host_ip}:{published}"


def _published(
  host_port: int, container_port: int, proto: str, binds: tuple[str, ...]
) -> list[str]:
  if not binds:
    return [_port_string(host_port, container_port, proto)]
  return [_port_string(host_port, container_port, proto, host_ip=ip) for ip in binds]


def _port_binds(port: "AssignedPort", data: "AppRunData") -> tuple[str, ...]:
  # Only kelsod reads an app's metrics, and it is on the host.
  return ("127.0.0.1",) if port.type == "prometheus" else data.port_binds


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

  self_healing: bool = False

  def line(self) -> str:
    return self.problem


@dataclass(frozen=True)
class ResolvedConnection:
  host_path: Path | None
  guest_path: str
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

  def env_name(self) -> str:
    return self.config.env_name()

  def env_val(self) -> str:
    return self.value if self.value is not None else ""


@dataclass(frozen=True)
class AssignedRoute:
  name: str
  subdomain: str
  run_unit_name: str
  host_port: int
  container_port: int
  scheme: Scheme
  # What reload and removal unpublish from, whatever the assignment says now.
  providers: tuple[str, ...] = ()

  @property
  def primary_provider(self) -> str:
    return self.providers[0] if self.providers else NONE_GATEWAY_PROVIDER_TAG

  def record(self) -> dict[str, Any]:
    return {**self.__dict__, "providers": list(self.providers)}

  @classmethod
  def from_record(cls, entry: Mapping[str, Any]) -> "AssignedRoute":
    fields = dict(entry)
    # Loads before multiple providers recorded the one tag as `provider`.
    if "provider" in fields:
      legacy = fields.pop("provider")
      fields.setdefault(
        "providers", [] if legacy == NONE_GATEWAY_PROVIDER_TAG else [legacy]
      )
    providers = fields.get("providers", ())
    if not isinstance(providers, (list, tuple)):
      raise TypeError(f"gateway providers must be a list, not {providers!r}")
    fields["providers"] = tuple(providers)
    if "scheme" in fields:
      fields["scheme"] = Scheme(fields["scheme"])
    # A route loaded before ports were split out still records `proto`; read
    # past it so its reload can unpublish it.
    return cls(**{k: v for k, v in fields.items() if k in cls.__dataclass_fields__})


@dataclass(frozen=True)
class AssignedPort:
  name: str
  run_unit_name: str
  host_port: int
  container_port: int
  proto: Literal["tcp", "udp"]
  type: str | None = None

  def record(self) -> dict[str, Any]:
    return dict(self.__dict__)


@dataclass(frozen=True)
class Restricted:
  subnet: str
  source: Path
  rules: str
  forwards: Mapping[str, str]


@dataclass(frozen=True)
class AppRunData:
  app: AppID
  run_path: Path
  app_domain: str | None
  volume_links: Mapping[str, VolumeLink]
  config_values: Mapping[str, ConfigValue]
  routes: Mapping[str, AssignedRoute]
  route_urls: Mapping[str, str]
  host_mounts: tuple[dict[str, Any], ...]
  issues: tuple[ConfigIssue, ...]
  network_mode: str
  ports: Mapping[str, AssignedPort] = field(default_factory=dict)
  connections: Mapping[str, ResolvedConnection] = field(default_factory=dict)
  restricted: "Restricted | None" = None
  route_binds: tuple[str, ...] = ()
  port_binds: tuple[str, ...] = ()
  sign_ins: Mapping[str, SignInEntry] = field(default_factory=dict)
  kelso_id: str = ""
  run_group: str = DEFAULT_RUN_GROUP
  # By run unit: the folder a unit that builds its image builds it from.
  builds: Mapping[str, Path] = field(default_factory=dict)

  @property
  def load_blockers(self) -> tuple[ConfigIssue, ...]:
    return tuple(issue for issue in self.issues if issue.load_blocking)

  @property
  def start_blockers(self) -> tuple[ConfigIssue, ...]:
    return tuple(issue for issue in self.issues if not issue.self_healing)

  def config_env(self) -> dict[str, str]:
    env = {c.env_name(): c.env_val() for c in self.config_values.values()}
    if self.restricted is not None:
      env[kproxy.RULES_ENV] = kproxy.rules_digest(self.restricted.rules)
    return env


def _load_config_values(
  spec: AppSpec, store: AppStore, issues: list[ConfigIssue], config_cmd: str
) -> dict[str, ConfigValue]:
  result = dict()
  for name, resolved in resolve_config(spec, store).items():
    config = resolved.config
    set_it = (
      f"Set with `{config_cmd} {spec.app} {name}={'-' if config.secret else '<value>'}`"
    )
    if resolved.problem:
      issues.append(ConfigIssue(resolved.problem, set_it))
    elif resolved.value is None:
      issues.append(
        ConfigIssue(f"config {name} is unset and no default specified", set_it)
      )
    result[name] = ConfigValue(config, resolved.value)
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
      issues.append(
        ConfigIssue(
          f"connection {name}: {kind.name} needs {host_path}, which does not exist",
          f"Make {host_path} available on this machine, or drop the connection",
          load_blocking=True,
        )
      )
      continue
    mounted = guest_path(name)
    resolved[name] = ResolvedConnection(
      host_path, mounted, kind.properties(config, mounted)
    )
  return resolved


def _host_volume_paths(
  spec: AppSpec,
  binds: Mapping[str, str],
  config: Config,
  issues: list[ConfigIssue],
) -> dict[str, Path]:
  paths = {}
  for name, volume in spec.volumes.items():
    if volume.kind != "host":
      continue
    bind_cmd = f"`kelso config {spec.app} volume.{name}=<host_volume>`"
    tag = binds.get(name)
    if tag is None:
      issues.append(
        ConfigIssue(
          f"volume {name}: not bound to a host volume", f"Bind with {bind_cmd}"
        )
      )
      continue
    host_vol = config.host_volumes.get(tag)
    if host_vol is None:
      known = ", ".join(sorted(config.host_volumes)) or "(none)"
      issues.append(
        ConfigIssue(
          f"volume {name}: bound to unknown host volume {tag!r}",
          f"Add [host_volume.{tag}] to config.toml, or re-bind with {bind_cmd}. "
          f"Known host volumes: {known}",
        )
      )
      continue
    if host_vol.readonly and not volume.readonly:
      issues.append(
        ConfigIssue(
          f"volume {name}: host volume {tag!r} is readonly, but the "
          f"app volume is writable",
          f"Declare {name} with readonly = true, or use a writable host volume",
        )
      )
      continue
    path = host_vol.path
    # Docker would create an empty directory at a missing bind source.
    # Files are allowed — a host volume may be a single file.
    if not path.exists():
      issues.append(
        ConfigIssue(
          f"volume {name}: host volume {tag!r} path does not exist: {path}",
          f"Make {path} available again, or re-bind with {bind_cmd}",
          load_blocking=True,
        )
      )
      continue
    if host_vol.require_mount and not path.is_mount():
      issues.append(
        ConfigIssue(
          f"volume {name}: host volume {tag!r} is not mounted at {path}",
          f"Mount the share at {path}, or clear require_mount on [host_volume.{tag}]",
          load_blocking=True,
        )
      )
      continue
    paths[name] = path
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
  source_gone = app_root is not None and not app_root.is_dir()
  if source_gone:
    issues.append(
      ConfigIssue(
        f"its bundle folder {app_root} is gone, and its app folders link there",
        "Put it back, or load it from where it is now with `kelso load --dev <path>`",
      )
    )
  for name, volume in spec.volumes.items():
    destination = run_path / volume.run_rel_path
    if volume.kind == "host":
      if (target := host_paths.get(name)) is not None:
        links[name] = VolumeLink(target, target, destination, mkdir=False)
    elif volume.kind == "app":
      if source_gone:
        continue
      src = volume.src or name
      if app_root is None:
        source, target = run_path / "app_bundle" / src, Path("../../app_bundle") / src
      else:
        source = target = app_root / src
      if not source.exists():
        issues.append(
          ConfigIssue(
            f"volume {name}: {source} does not exist",
            "Add it to the bundle, or fix the volume's src",
          )
        )
        continue
      links[name] = VolumeLink(source, target, destination, mkdir=False)
    elif (root := data_roots.get(volume.kind)) is not None:
      links[name] = VolumeLink(root / name, root / name, destination, mkdir=True)
  return links


def build_context(root: Path, folder: str, *, check_links: bool = True) -> Path:
  context = root / folder
  dockerfile = context / "Dockerfile"
  if not context.is_dir():
    raise ValueError(f"build: {context} is not a folder. Add it, or fix build.")
  if not dockerfile.is_file():
    raise ValueError(f"build: {context} has no Dockerfile. Add one, or fix build.")
  if check_links:
    root_resolved = root.resolve()
    for path in (context, *_linked_files(context)):
      if not path.resolve().is_relative_to(root_resolved):
        raise ValueError(
          f"build: {path} links to {path.resolve()}, outside the bundle. Copy what "
          "it builds from into the bundle instead."
        )
  return context


def _linked_files(folder: Path) -> Iterator[Path]:
  """Everything under folder, through links to folders too, as a copy of the
  bundle holds it. Each folder is yielded before it is entered."""
  seen = set()
  for here, folders, files in folder.walk(follow_symlinks=True):
    if (real := here.resolve()) in seen:
      folders.clear()
      continue
    seen.add(real)
    yield from (here / name for name in (*folders, *files))


def build_contexts(
  spec: AppSpec, root: Path, *, check_links: bool = True
) -> dict[str, Path]:
  contexts: dict[str, Path] = {}
  problems = []
  for name, unit in spec.run_units.items():
    if unit.build is None:
      continue
    try:
      contexts[name] = build_context(root, unit.build, check_links=check_links)
    except ValueError as e:
      problems.append(f"[run.{name}] {e}")
  if problems:
    raise ValueError("\n".join(problems))
  return contexts


def build_repo(app: AppID | str, unit_name: str) -> str:
  return re.sub(r"[^a-z0-9]+", "-", f"kelso-{app}-{unit_name}".lower()).strip("-")


def build_tag(app: AppID | str, unit_name: str, context: Path) -> str:
  try:
    return f"{build_repo(app, unit_name)}:{folder_digest(context)}"
  except OSError as e:
    raise ValueError(
      f"{e.filename}: {e.strerror}. {app}'s {unit_name} image is built from "
      f"{context}, so kelso must be able to read all of it."
    ) from e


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
    issues.extend(
      ConfigIssue(
        f"volume {name}: {root} links to {dangling}, which does not exist",
        f"Mount what should be at {dangling}, or re-point {root}",
        load_blocking=True,
      )
      for name, volume in spec.volumes.items()
      if volume.kind == kind
    )
  binds = ctx.app_store(spec.app).list_binds()
  return volume_links(
    spec,
    _host_volume_paths(spec, binds, config, issues),
    config.run_root / spec.app,
    data_roots,
    issues,
    app_root=ctx.dev_source(spec.app),
  )


def _compare_route(
  app: AppID,
  issues: list[ConfigIssue],
  spec_route: AppRoute,
  conf_route: AssignedRoute,
) -> None:
  reload_fix = f"Reload it with `kelso load {app}`"

  def mismatch(field: str, from_spec: Any, from_config: Any):
    issues.append(
      ConfigIssue(
        f"route {spec_route.route_name}: {field} mismatch: manifest={from_spec} config={from_config}",
        reload_fix,
        self_healing=True,
      )
    )

  if spec_route.route_name != conf_route.name:
    mismatch("name", spec_route.route_name, conf_route.name)
  if spec_route.run_unit_name != conf_route.run_unit_name:
    mismatch("run unit", spec_route.run_unit_name, conf_route.run_unit_name)

  if spec_route.needs_allocation:
    if conf_route.host_port == -1:
      issues.append(
        ConfigIssue(
          f"route {spec_route.route_name}: host port not allocated",
          reload_fix,
          self_healing=True,
        )
      )
  else:
    if spec_route.host_port != conf_route.host_port:
      mismatch("host port", spec_route.host_port, conf_route.host_port)
  if spec_route.container_port != conf_route.container_port:
    mismatch("container port", spec_route.container_port, conf_route.container_port)
  if spec_route.scheme != conf_route.scheme:
    mismatch("scheme", spec_route.scheme, conf_route.scheme)


def route_host_port(
  spec: AppSpec, name: str, assigned: AssignedRoute | None
) -> int | None:
  if spec.network_mode == "host":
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
  found_routes = loaded_routes(spec.app, ctx)

  missing_routes = set(spec.routes.keys()) - set(found_routes.keys())
  extra_routes = set(found_routes.keys()) - set(spec.routes.keys())
  reload_fix = f"Reload it with `kelso load {spec.app}`"

  for name in sorted(missing_routes):
    issues.append(
      ConfigIssue(
        f"route {name}: declared but not allocated",
        reload_fix,
        self_healing=True,
      )
    )
  for name in sorted(extra_routes):
    issues.append(
      ConfigIssue(
        f"route {name}: allocated but not in the manifest",
        reload_fix,
        self_healing=True,
      )
    )

  loaded = {}
  for name, configd in found_routes.items():
    from_spec = spec.routes.get(name)
    if from_spec is None:
      continue

    _compare_route(spec.app, issues, from_spec, configd)
    loaded[name] = configd

  return loaded


def _load_ports(
  spec: AppSpec, issues: list[ConfigIssue], ctx: KelsoCtx
) -> dict[str, AssignedPort]:
  found = {
    name: AssignedPort(**entry)
    for name, entry in ctx.kelso_db.list_ports(str(spec.app)).items()
  }
  loaded = {}
  for name in sorted(set(spec.ports) | set(found)):
    declared, assigned = spec.ports.get(name), found.get(name)
    if (
      declared is None
      or assigned is None
      or (
        (declared.run_unit_name, declared.container_port, declared.proto, declared.type)
        != (
          assigned.run_unit_name,
          assigned.container_port,
          assigned.proto,
          assigned.type,
        )
        or (not declared.needs_allocation and declared.host_port != assigned.host_port)
      )
    ):
      issues.append(
        ConfigIssue(
          f"port {name}: the manifest and what was loaded differ",
          f"Reload it with `kelso load {spec.app}`",
          self_healing=True,
        )
      )
      continue
    loaded[name] = assigned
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
      continue
    if not route.subdomain:
      continue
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
  return resolve_value(spec, ctx.existing_app_store(spec.app), "subdomain").value


def resolved_run_group(spec: AppSpec | None, store: AppStore | None) -> str:
  if spec is None:
    return DEFAULT_RUN_GROUP
  return resolve_value(spec, store, "run_group").value or DEFAULT_RUN_GROUP


def run_group(app: AppID | str, ctx: KelsoCtx, spec: AppSpec | None) -> str:
  return resolved_run_group(spec, ctx.existing_app_store(app))


def _app_domain(
  routes: Mapping[str, AssignedRoute], config: Config, subdomain: str | None
) -> str | None:
  if subdomain is None:
    return None
  main = routes.get(PRIMARY_ROUTE_NAME)
  return f"{subdomain}.{config.provider_domain(main.primary_provider if main else '')}"


def _env_substitutions(
  spec: AppSpec, run_unit: AppRunUnit, data: AppRunData
) -> dict[str, str]:
  volumes = ",".join(
    _env_kvpair(name, bound.guest_path) for name, bound in run_unit.volumes.items()
  )
  cmd = " ".join(run_unit.command) if run_unit.command else ""
  routes = ",".join(
    _env_kvpair(name, str(data.routes[name].container_port)) for name in run_unit.routes
  )
  ports = ",".join(
    _env_kvpair(name, str(data.ports[name].container_port)) for name in run_unit.ports
  )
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
    f"{KLSO_KEY_PREFIX}kelso_id": data.kelso_id,
    f"{KLSO_KEY_PREFIX}volumes": volumes,
    f"{KLSO_KEY_PREFIX}cmd": cmd,
    f"{KLSO_KEY_PREFIX}routes": routes,
    f"{KLSO_KEY_PREFIX}ports": ports,
  }


HEALTHCHECK_TIMING = {"interval": "60s", "start_period": "2m", "start_interval": "5s"}

SECRET_SHOWN = "<secret>"

# Blocks setuid escalation inside a container; images that sudo at runtime need
# `security_opt` of their own in [run.<unit>.compose].
SECURITY_OPT = ["no-new-privileges:true"]


def shown_environment(
  spec: AppSpec, run_unit: AppRunUnit, data: AppRunData
) -> dict[str, str]:
  substitutions = _env_substitutions(spec, run_unit, data)
  for name, config in spec.config.items():
    value = data.config_values.get(name)
    substitutions[name] = (
      SECRET_SHOWN if config.secret else value.env_val() if value else ""
    )
  return {
    str(k): EnvTemplate(str(v)).safe_substitute(substitutions)
    for k, v in run_unit.environment.items()
  }


def _depends_on_kproxy(depends_on: Any) -> dict[str, Any]:
  if isinstance(depends_on, list):
    depends_on = {name: {"condition": "service_started"} for name in depends_on}
  return {
    **(depends_on or {}),
    kproxy.KPROXY_SERVICE: {"condition": "service_healthy"},
  }


def make_compose_dict(spec: AppSpec, data: AppRunData) -> dict[str, Any]:
  restricted = data.restricted
  if data.network_mode in PROXIED_MODES and restricted is None:
    raise ValueError(
      f"App {spec.app} runs behind kproxy but has no subnet or kproxy source"
    )
  services: dict[str, Any] = {}
  for run_name, run_unit in spec.run_units.items():
    # The validator has already checked every dotted `${...}`, so the only way one
    # survives unsubstituted is a route that was never allocated.
    environment = {
      str(k): EnvTemplate(str(v)).safe_substitute(
        _env_substitutions(spec, run_unit, data)
      )
      for k, v in run_unit.environment.items()
    }
    labels = {str(k): str(v) for k, v in run_unit.labels.items()}
    if data.app_domain:
      labels[KELSO_SUBDOMAIN_LABEL] = data.app_domain

    service: dict[str, Any] = {}
    if run_unit.build is None:
      service["image"] = run_unit.image
    else:
      context = data.builds[run_name]
      service["image"] = build_tag(spec.app, run_name, context)
      raw_context = (
        f"./{context.relative_to(data.run_path)}"
        if context.is_relative_to(data.run_path)
        else str(context)
      )
      # `$$` is compose's literal dollar; a lone one is a compose variable.
      service["build"] = {"context": raw_context.replace("$", "$$")}
      # The image exists nowhere but here: build it rather than try to pull it.
      service["pull_policy"] = "never"
    service["hostname"] = run_unit.hostname

    if run_unit.healthcheck is not None:
      service["healthcheck"] = {
        # `$$` is compose's literal dollar; a lone one is a compose variable.
        "test": ["CMD", *(arg.replace("$", "$$") for arg in run_unit.healthcheck)],
        **HEALTHCHECK_TIMING,
      }

    # At boot kelsod starts apps by run_group, so docker brings back only
    # `always`, which has to be up before kelsod is.
    # The cap makes docker give up on a crash loop and leave the container
    # exited, which is how kelso sees the app as failed.
    always = "unless-stopped" if data.run_group == ALWAYS else "on-failure:5"
    service["restart"] = always if run_unit.restart == "yes" else "no"

    # Rotate container logs; dockerd otherwise keeps every byte. Deliberately not a
    # managed key, so a manifest's own `logging` overrides it below.
    service["logging"] = {
      "driver": "json-file",
      "options": {"max-size": "10m", "max-file": "3"},
    }
    service["security_opt"] = list(SECURITY_OPT)

    mounts = [
      _mount(bound.volume.run_rel_path, bound.guest_path, readonly=bound.readonly)
      for bound in run_unit.volumes.values()
    ]
    for name in run_unit.connections:
      conn = data.connections.get(name)
      if conn is not None and conn.host_path is not None:
        mounts.append(_mount(str(conn.host_path), conn.guest_path, readonly=False))
    mounts.extend(data.host_mounts)
    if mounts:
      service["volumes"] = mounts

    if run_unit.command:
      # `$` is the container's, as in a healthcheck; compose would interpolate it.
      service["command"] = [arg.replace("$", "$$") for arg in run_unit.command]

    if restricted:
      service["networks"] = [kproxy.INTERNAL_NETWORK]
      service["dns"] = [kproxy.proxy_address(restricted.subnet)]
    elif run_unit.routes or run_unit.ports:
      service["ports"] = [
        published
        for name in run_unit.routes
        for published in _published(
          data.routes[name].host_port,
          data.routes[name].container_port,
          "tcp",
          data.route_binds,
        )
      ] + [
        published
        for name in run_unit.ports
        for published in _published(
          data.ports[name].host_port,
          data.ports[name].container_port,
          data.ports[name].proto,
          _port_binds(data.ports[name], data),
        )
      ]

    if spec.network_mode == "host":
      service["network_mode"] = "host"

    if labels:
      service["labels"] = labels

    service["environment"] = environment

    if run_unit.mem_limit:
      service["mem_limit"] = run_unit.mem_limit
    if run_unit.cpus:
      service["cpus"] = run_unit.cpus

    # The manifest validator guarantees this never shadows a kelso-managed key.
    service.update(run_unit.compose_extra)
    if restricted:
      service["depends_on"] = _depends_on_kproxy(service.get("depends_on"))

    services[str(run_name)] = service

  compose: dict[str, Any] = {
    "name": _project_name(str(spec.app)),
    "services": services,
  }
  if restricted:
    route_ports = {(route.host_port, "tcp") for route in data.routes.values()}
    port_binds = {
      (p.host_port, p.proto): _port_binds(p, data) for p in data.ports.values()
    }
    services[kproxy.KPROXY_SERVICE] = kproxy.compose_service(
      source=restricted.source,
      subnet=restricted.subnet,
      ports=[
        published
        for i, (_, host_port, _, _, proto) in enumerate(
          _ingress(data.routes, data.ports)
        )
        for published in _published(
          host_port,
          kproxy.ingress_port(i),
          proto,
          data.route_binds
          if (host_port, proto) in route_ports
          else port_binds[(host_port, proto)],
        )
      ],
    )
    services[kproxy.KPROXY_SERVICE]["security_opt"] = list(SECURITY_OPT)
    compose["networks"] = kproxy.compose_networks(restricted.subnet)
  return compose


def write_compose(spec: AppSpec, run_data: AppRunData, ctx: KelsoCtx) -> dict[str, Any]:
  compose = make_compose_dict(spec, run_data)
  with open(ctx.loaded_paths(spec.app).compose_path, "w") as f:
    yaml.safe_dump(compose, f, sort_keys=False)
  return compose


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
  kelso_id: str = "",
  builds: Mapping[str, Path] | None = None,
) -> AppRunData:
  config_values = _load_config_values(spec, store, issues, config_cmd)
  mode = resolved_network_mode(spec, store)
  addresses = _http_addresses(spec, issues, config_values, config_cmd)
  restricted = _restricted(spec, mode, subnet, store, issues, addresses, routes, ports)
  connections = _load_connections(spec, mode, addresses, issues, config)
  return AppRunData(
    app=spec.app,
    run_path=run_path,
    app_domain=_app_domain(
      routes, config, resolve_value(spec, store, "subdomain").value
    ),
    volume_links=links,
    config_values=config_values,
    routes=routes,
    route_urls=_route_urls(
      routes,
      config,
      host_network=spec.network_mode == "host",
      link_address=link_address,
    ),
    ports=ports,
    host_mounts=_host_mounts(),
    connections=connections,
    issues=tuple(issues),
    network_mode=mode,
    restricted=restricted,
    sign_ins={
      name: route.sign_in for name, route in spec.routes.items() if route.sign_in
    },
    route_binds=route_binds,
    port_binds=port_binds,
    kelso_id=kelso_id,
    run_group=resolved_run_group(spec, store),
    builds=builds or {},
  )


def load_run_data(
  spec: AppSpec, ctx: KelsoCtx, *, check_build_links: bool = False
) -> AppRunData:
  issues: list[ConfigIssue] = []
  routes = _load_routes(spec, issues, ctx)
  ports = _load_ports(spec, issues, ctx)
  links = _load_volume_links(spec, issues, ctx)
  subnet = ctx.kelso_db.get_subnet(spec.app)
  if subnet is None and network_mode(spec, ctx) in PROXIED_MODES:
    issues.append(
      ConfigIssue(
        "network: no subnet allocated",
        f"Run `kelso load {spec.app}`",
        self_healing=True,
      )
    )
  route_binds = _route_binds(ctx.config.route_address, issues) if routes else ()
  paths = ctx.loaded_paths(spec.app)
  try:
    builds = build_contexts(
      spec,
      ctx.dev_source(spec.app) or paths.bundle_path_in_run,
      check_links=check_build_links,
    )
  except ValueError as e:
    builds = {}
    issues.append(ConfigIssue(str(e), None, load_blocking=True))
  return build_run_data(
    spec,
    ctx.app_store(spec.app),
    ctx.config,
    run_path=paths.run_path,
    routes=routes,
    ports=ports,
    links=links,
    subnet=subnet,
    issues=issues,
    config_cmd=PROD_CONFIG_CMD,
    route_binds=route_binds,
    kelso_id=ctx.kelso_id(),
    builds=builds,
  )


def _route_binds(address: RouteAddress, issues: list[ConfigIssue]) -> tuple[str, ...]:
  if not address:
    issues.append(
      ConfigIssue(
        "route_address is unset, so routes cannot be published",
        'Set route_address = "<an IP, or adapters such as eth0>" in config.toml',
      )
    )
    return ()
  fix = "Fix route_address in config.toml, or bring up the network it is on"
  try:
    binds = address.addresses()
  except RouteAddressError as e:
    issues.append(ConfigIssue(f"{e}, so routes cannot be published", fix))
    return ()
  if address.ip and not address_on_host(address.ip):
    issues.append(
      ConfigIssue(
        f"route_address {address.ip} is not an address on this host, so its "
        f"routes cannot be published",
        fix,
      )
    )
  return binds


def moved_route_binds(spec: AppSpec, ctx: KelsoCtx) -> str | None:
  compose_path = ctx.loaded_paths(spec.app).compose_path
  if not spec.routes or spec.network_mode == "host" or not compose_path.is_file():
    return None
  compose = yaml.safe_load(compose_path.read_text()) or {}
  # Only routes follow route_address: a prometheus port is always on loopback.
  routed = {str(route.host_port) for route in loaded_routes(spec.app, ctx).values()}
  bound: set[str] = set()
  for service in (compose.get("services") or {}).values():
    for port in service.get("ports") or ():
      parts = str(port).rsplit(":", 2)
      if len(parts) == 3 and parts[1] in routed:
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
  return resolved_network_mode(spec, ctx.existing_app_store(spec.app))


def _ingress(
  routes: Mapping[str, AssignedRoute], ports: Mapping[str, AssignedPort]
) -> list[tuple[str, int, str, int, str]]:
  return sorted(
    [
      (name, route.host_port, route.run_unit_name, route.container_port, "tcp")
      for name, route in routes.items()
    ]
    + [
      (name, port.host_port, port.run_unit_name, port.container_port, port.proto)
      for name, port in ports.items()
    ]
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
    needs = EnvTemplate(entry.address).get_identifiers()
    if not set(needs) <= config.keys():
      continue
    try:
      addresses[name] = kproxy.forward_target(
        EnvTemplate(entry.address).safe_substitute(config)
      )
    except ValueError as e:
      fix = " ".join(f"{ref}=<host:port>" for ref in needs)
      issues.append(
        ConfigIssue(
          f"connection {name}: {e}",
          f"Run `{config_cmd} {spec.app} {fix}`",
        )
      )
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
    issues.append(
      ConfigIssue(
        f"network mode {mode!r}: kproxy's source is missing from this kelso",
        "Reinstall kelso",
        load_blocking=True,
      )
    )
  if subnet is None or source is None:
    return None
  web = web_rules(spec.connections, store.list_hosts())
  rules = kproxy.rules_text(
    web.allowed_hosts,
    forwards,
    _ingress(routes, ports),
    default=PROXIED_MODES[mode],
    denied=web.denied_by_you,
  )
  return Restricted(subnet, source, rules, dict(forwards))
