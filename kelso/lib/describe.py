"""An app's access card: what loading it gives it, shown by the CLI and kelso-ui.

One item per thing the operator might object to, most dangerous first. When the
app has saved settings (network mode, host binds, config), the items read them,
so the card for a bundle shows what loading it would give it.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal

from kelso.lib.config import Config
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import (
  PROXIED_MODES,
  HttpConnection,
  MountConnection,
  WebConnection,
  network_connections,
)
from kelso.lib.mdns import announced
from kelso.lib.run_layout import (
  AppRunData,
  provider_route_urls,
  resolved_subdomain,
  route_host_port,
)
from kelso.lib.spec import AppPort, AppSpec
from kelso.lib.store import AppStore
from kelso.lib.util import EnvTemplate

Level = Literal["danger", "caution", "info"]

_LEVELS: tuple[Level, ...] = ("danger", "caution", "info")
_MODES: dict[str, tuple[Level, str]] = {
  "host": ("danger", "host — shares the host's network and ports"),
  "open": ("caution", "open — reaches any internet or LAN host, unlogged"),
  "watch": ("caution", "watch — reaches anything; kelso logs every host"),
  "ask": ("info", "ask — unlisted hosts wait for your approval"),
  "restrict": ("info", "restrict — listed destinations only"),
}
_BADGES = {"danger": "[DANGER]", "caution": "[caution]", "info": "[info]"}


@dataclass(frozen=True)
class AccessItem:
  category: str
  level: Level
  summary: str
  details: tuple[str, ...] = ()
  # The manifest key this comes from, as a path; empty when no one key does.
  source: tuple[str, ...] = ()


def access_card(spec: AppSpec, ctx: KelsoCtx | None = None) -> tuple[AccessItem, ...]:
  """spec's access, most dangerous first, read with the app's saved settings."""
  store = ctx.existing_app_store(spec.app) if ctx is not None else None
  saved_mode = store.get_network_mode() if store is not None else None
  mode = saved_mode or spec.network_mode
  assigned = ctx.kelso_db.list_ports(str(spec.app)) if ctx is not None else {}
  items = [
    *_host_access(spec, store),
    *_outbound(spec, mode, store),
    *_inbound(spec, mode, assigned),
  ]
  # A stable sort keeps the category order within each level.
  return tuple(sorted(items, key=lambda item: _LEVELS.index(item.level)))


def access_view(spec: AppSpec, ctx: KelsoCtx | None = None) -> list[dict[str, Any]]:
  return [
    asdict(p) | {"details": list(p.details), "source": list(p.source)}
    for p in access_card(spec, ctx)
  ]


def format_access_card(
  items: Sequence[AccessItem], *, heading: str = "Access Card", indent: str = "  "
) -> str:
  badge_w = max(len(_BADGES[item.level]) for item in items)
  cat_w = max(len(item.category) for item in items)
  detail_pad = f"{indent}{' ' * (badge_w + 2 + cat_w + 2)}"
  lines = [heading]
  for item in items:
    badge = _BADGES[item.level]
    lines.append(
      f"{indent}{badge:<{badge_w}}  {item.category:<{cat_w}}  {item.summary}"
    )
    lines += [f"{detail_pad}{detail}" for detail in item.details]
  return "\n".join(lines)


def _host_access(spec: AppSpec, store: AppStore | None) -> list[AccessItem]:
  items = [
    AccessItem(
      "Host access",
      "danger",
      f"{name} → {conn.kind.desc}",
      source=("connections", name),
    )
    for name, conn in spec.connections.items()
    if isinstance(conn, MountConnection)
  ]
  items += [
    AccessItem(
      "Host access",
      "danger",
      f"{w.run_unit}: {option} = {json.dumps(value, default=str)}"
      " (docker option kelso doesn't check)",
      source=("run", w.run_unit, "compose", option),
    )
    for w in spec.compose_warnings
    for option, value in w.options.items()
  ]
  binds = store.list_binds() if store is not None else {}
  for name, volume in spec.volumes.items():
    if volume.kind != "host":
      continue
    where = binds.get(name, "not bound yet")
    level, access = (
      ("info", "read-only") if volume.readonly else ("caution", "read/write")
    )
    items.append(
      AccessItem(
        "Host access", level, f"{name}: {where} ({access})", source=("volumes", name)
      )
    )
  return items or [AccessItem("Host access", "info", "none")]


def _outbound(spec: AppSpec, mode: str, store: AppStore | None) -> list[AccessItem]:
  network = network_connections(spec.connections)
  defaults = {n: c.default for n, c in spec.config.items() if c.has_default()}
  values = dict(defaults)
  if store is not None:
    for name, entry in spec.config.items():
      if entry.secret:
        continue
      is_secret, value = store.get_config(name)
      if value is not None and not is_secret:
        values[name] = value

  details: list[str] = []
  chosen: list[AccessItem] = []
  for name, entry in network.items():
    if isinstance(entry, WebConnection):
      # Outside kproxy nothing enforces or logs these hosts.
      if mode in PROXIED_MODES:
        details.append(f"{name}: {', '.join(entry.hosts)}")
    elif isinstance(entry, HttpConnection):
      address = EnvTemplate(entry.address)
      target = address.safe_substitute(values)
      needs = address.get_identifiers()
      if not all(n in defaults and values[n] == defaults[n] for n in needs):
        details.append(f"{name}: {target}")
      # Open and watch already reach anything, so a chosen address adds nothing.
      elif mode in ("restrict", "ask"):
        chosen.append(
          AccessItem(
            "Outbound",
            "danger",
            f"{name}: {target} (chosen by app)",
            source=("connections", name),
          )
        )
      else:
        details.append(f"{name}: {target} (chosen by app)")

  level, summary = _MODES[mode]
  if mode == "restrict" and not network:
    summary = "restrict — no outbound network access"
  if mode != spec.network_mode:
    summary += f" (set by you; manifest: {spec.network_mode})"
  return [
    *chosen,
    AccessItem("Outbound", level, summary, tuple(details), _mode_source(spec, mode)),
  ]


def _mode_source(spec: AppSpec, mode: str) -> tuple[str, ...]:
  """Where the mode comes from, unless the operator's own setting replaced it."""
  return ("app", "network_mode") if mode == spec.network_mode else ()


def _inbound(
  spec: AppSpec, mode: str, assigned: Mapping[str, Mapping[str, Any]]
) -> list[AccessItem]:
  if mode == "host":
    return [
      AccessItem(
        "Inbound",
        "danger",
        "any port on the host (host network)",
        source=_mode_source(spec, mode),
      )
    ]
  items = []
  # Host ports bypass kelso's proxy, login and TLS: anything that reaches the host
  # reaches them.
  for name, port in spec.ports.items():
    line = f"{name}: {port.run_unit_name}:{port.container_port}/{port.proto}"
    host_port = None if port.needs_allocation else port.host_port
    saved = assigned.get(name)
    if host_port is None and saved and _same_port(port, saved):
      host_port = saved["host_port"]
    if host_port is not None:
      line += f" on host port {host_port}"
    source = ("run", port.run_unit_name, "ports", name)
    items.append(AccessItem("Inbound", "caution", line, source=source))
  for name, route in spec.routes.items():
    admin = ", admin" if route.admin else ""
    items.append(AccessItem("Inbound", "info", f"{name}: route through kelso{admin}"))
  return items or [AccessItem("Inbound", "info", "none")]


def _same_port(port: AppPort, saved: Mapping[str, Any]) -> bool:
  declared = (port.run_unit_name, port.container_port, port.proto)
  return declared == (saved["run_unit_name"], saved["container_port"], saved["proto"])


@dataclass(frozen=True)
class RouteFact:
  name: str
  unit: str
  desc: str
  admin: bool
  scheme: str
  container_port: int
  # As recorded at load; None when not loaded.
  host_port: int | None
  url: str | None
  host_url: str | None
  # (tag, url), primary first.
  providers: tuple[tuple[str, str], ...]
  # Its host port under the name kelsod announces over mDNS, while it does.
  mdns_url: str | None = None


@dataclass(frozen=True)
class PortFact:
  name: str
  unit: str
  desc: str
  proto: str
  container_port: int
  # As recorded at load; None when not loaded.
  host_port: int | None
  # The manifest's fixed host port; None when kelso allocates one.
  declared_host_port: int | None


@dataclass(frozen=True)
class VolumeFact:
  name: str
  kind: str
  readonly: bool
  # Where it is mounted from; None when it has no link yet.
  path: str | None
  # Where kelso places a volume of this kind, linked or not.
  default_path: str | None
  bind: str | None


@dataclass(frozen=True)
class AppDescription:
  routes: tuple[RouteFact, ...]
  ports: tuple[PortFact, ...]
  volumes: tuple[VolumeFact, ...]


def describe(
  spec: AppSpec, run_data: AppRunData | None, ctx: KelsoCtx
) -> AppDescription:
  """`run_data` is None for a bundle that is not loaded."""
  host = ctx.config.link_address
  store = ctx.existing_app_store(spec.app) if run_data is not None else None
  mdns_names = announced(store) if store else {}
  routes = []
  for name, route in spec.routes.items():
    assigned = run_data.routes.get(name) if run_data else None
    port = route_host_port(spec, name, assigned)
    host_url = f"{route.scheme}://{host}:{port}" if port else None
    mdns_name = mdns_names.get(name)
    providers = provider_route_urls(assigned, ctx.config) if assigned else {}
    routes.append(
      RouteFact(
        name=name,
        unit=route.run_unit_name,
        desc=route.desc,
        admin=route.admin,
        scheme=route.scheme,
        container_port=route.container_port,
        host_port=assigned.host_port if assigned else None,
        url=run_data.route_urls.get(name) if run_data else None,
        host_url=host_url,
        providers=tuple(providers.items()),
        mdns_url=(
          f"{route.scheme}://{mdns_name}:{port}" if mdns_name and port else None
        ),
      )
    )

  ports = []
  for name, port in spec.ports.items():
    assigned_port = run_data.ports.get(name) if run_data else None
    ports.append(
      PortFact(
        name=name,
        unit=port.run_unit_name,
        desc=port.desc,
        proto=port.proto,
        container_port=port.container_port,
        host_port=assigned_port.host_port if assigned_port else None,
        declared_host_port=None if port.needs_allocation else port.host_port,
      )
    )

  binds = ctx.app_store(spec.app).list_binds() if run_data else {}
  volumes = []
  for name, volume in spec.volumes.items():
    link = run_data.volume_links.get(name) if run_data else None
    if volume.kind == "app":
      path = volume.in_bundle
    else:
      path = str(link.source) if link else None
    root = ctx.config.volume_roots.get(volume.kind)
    volumes.append(
      VolumeFact(
        name=name,
        kind=volume.kind,
        readonly=volume.readonly,
        path=path,
        default_path=str(root / spec.app / name) if root else None,
        bind=binds.get(name) if volume.kind == "host" else None,
      )
    )
  return AppDescription(tuple(routes), tuple(ports), tuple(volumes))


LABEL_WIDTH = len("Containers:")


def published_urls(spec: AppSpec, run_data: AppRunData, ctx: KelsoCtx) -> list[str]:
  routes = describe(spec, run_data, ctx).routes
  return [url for route in routes for _, url in route.providers]


def route_lines(
  routes: Sequence[RouteFact], published: Mapping[str, Sequence[str]] | None = None
) -> list[str]:
  lines: list[str] = []
  for route in routes:
    where = route.host_url or "(no host port allocated)"
    line = f"{route.name}: {route.unit}:{route.container_port} <- {where}"
    if published is None:
      urls: Sequence[str] = [url for _, url in route.providers]
    else:
      urls = published.get(route.name, ())
    if urls:
      line += f" <- {', '.join(urls)}"
    if route.admin:
      line += " (admin)"
    lines.append(line)
    if route.mdns_url:
      lines.append(
        f"{route.name}: {route.unit}:{route.container_port} <- {route.mdns_url} (mDNS)"
      )
  return lines


def port_lines(ports: Sequence[PortFact], host: str) -> list[str]:
  lines: list[str] = []
  for port in ports:
    host_port = port.declared_host_port if port.host_port is None else port.host_port
    where = "(no host port allocated)" if host_port is None else f"{host}:{host_port}"
    lines.append(
      f"{port.name}: {port.unit}:{port.container_port}/{port.proto} <- {where}"
    )
  return lines


def config_lines(spec: AppSpec, ctx: KelsoCtx, *, loaded: bool) -> list[str]:
  store = ctx.existing_app_store(spec.app) if loaded else None
  lines: list[str] = []
  for name, entry in spec.config.items():
    secret, value = store.get_config(name) if store else (entry.secret, None)
    if secret and (store is None or value is not None):
      display = "(secret)"
    elif value is not None:
      display = value
    else:
      display = f"{entry.default} (default)" if entry.has_default() else "(required)"
    lines.append(f"{name}: {display}")
  return lines


def _volume_where(volume: VolumeFact) -> str | None:
  if volume.path is not None:
    return volume.path
  return "(unbound)" if volume.kind == "host" else volume.default_path


def volume_lines(volumes: Sequence[VolumeFact]) -> list[str]:
  lines = []
  for volume in volumes:
    kind = f"{volume.kind}, read-only" if volume.readonly else volume.kind
    if (where := _volume_where(volume)) is not None:
      lines.append(f"{volume.name} ({kind}): {where}")
  return lines


def volume_root_lines(config: Config) -> list[str]:
  lines = []
  for kind, root in config.volume_roots.items():
    line = f"{kind + ':':<6} {root}"
    if root.is_symlink():
      line += f" -> {root.readlink()}"
      if config.dangling_volume_root(kind) is not None:
        line += " (missing)"
    lines.append(line)
  return lines


def location_receipt(
  spec: AppSpec,
  run_data: AppRunData,
  ctx: KelsoCtx,
  *,
  heading: str | None = None,
) -> str:
  description = describe(spec, run_data, ctx)
  data = [
    f"{volume.name}: {_volume_where(volume)}"
    for volume in description.volumes
    if volume.kind == "data" and not volume.readonly
  ]
  return "\n".join(
    [
      heading if heading is not None else f"Running {spec.app}",
      *_labeled_block("Containers:", _container_lines(spec)),
      *_labeled_block("Routes:", route_lines(description.routes)),
      *_labeled_block("Ports:", port_lines(description.ports, ctx.config.link_address)),
      *(_labeled_line("Data:", line) for line in data),
      _labeled_line("Logs:", f"kelso logs -f {spec.app}"),
    ]
  )


def status_receipt(
  spec: AppSpec,
  run_data: AppRunData | None,
  ctx: KelsoCtx,
  *,
  full: bool = False,
  containers: Mapping[str, str] | None = None,
  notes: tuple[str, ...] = (),
  bundle_line: str | None = None,
  state_line: str | None = None,
  last_action: str | None = None,
) -> str:
  """`containers` maps a run unit to what docker says it is doing."""
  app_id = spec.app
  lines: list[str] = [f"{app_id}"]
  if state_line is not None:
    lines.append(_labeled_line("State:", state_line))
  if bundle_line is not None:
    lines.append(_labeled_line("Bundle:", bundle_line))
  about = [
    ("Version:", spec.version),
    ("About:", spec.description if full else None),
    ("Author:", spec.author if full else None),
    ("URL:", spec.url if full else None),
  ]
  lines += [_labeled_line(label, value) for label, value in about if value]
  lines += _labeled_block(
    "Containers:", _container_lines(spec, containers, images=full)
  )

  description = describe(spec, run_data, ctx)
  if run_data is not None:
    lines += _labeled_block("Routes:", route_lines(description.routes))
  elif spec.routes and (subdomain := resolved_subdomain(spec, ctx)):
    lines.append(_labeled_line("Routes:", f"subdomain={subdomain}"))

  if full:
    card = format_access_card(
      access_card(spec, ctx), heading="  Access Card", indent="    "
    )
    lines += ["", card, ""]
    lines += _labeled_block("Volumes:", volume_lines(description.volumes))
    lines += _labeled_block(
      "Config:", config_lines(spec, ctx, loaded=run_data is not None)
    )
    if last_action is not None:
      lines.append(_labeled_line("Last action:", last_action))
    if run_data is not None:
      lines.append(_labeled_line("Logs:", f"kelso logs -f {app_id}"))
  lines += [_labeled_line("Note:", note) for note in notes]
  return "\n".join(lines)


def _container_lines(
  spec: AppSpec, doing: Mapping[str, str] | None = None, *, images: bool = True
) -> list[str]:
  lines = []
  for name, unit in spec.run_units.items():
    line = name
    if doing is not None:
      line += f": {doing.get(name, 'not running')}"
    if images:
      line += f", image={unit.image}"
    lines.append(line)
  return lines


def _labeled_block(label: str, values: Sequence[str]) -> list[str]:
  return [_labeled_line(label if i == 0 else "", v) for i, v in enumerate(values)]


def _labeled_line(label: str, value: str) -> str:
  return f"  {label:<{LABEL_WIDTH}}  {value}"
