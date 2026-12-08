from collections.abc import Mapping, Sequence

from kelso.lib.access import access_card, format_access_card
from kelso.lib.config import Config
from kelso.lib.describe import PortFact, RouteFact, VolumeFact, describe
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import AppRunData, resolved_subdomain
from kelso.lib.spec import AppSpec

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
    host_port = (
      port.host_port if port.host_port is not None else port.declared_host_port
    )
    where = "(no host port allocated)" if host_port is None else f"{host}:{host_port}"
    lines.append(
      f"{port.name}: {port.unit}:{port.container_port}/{port.proto} <- {where}"
    )
  return lines


def config_lines(spec: AppSpec, ctx: KelsoCtx, *, loaded: bool) -> list[str]:
  if not spec.config:
    return []
  store = ctx.existing_app_store(spec.app) if loaded else None
  lines: list[str] = []
  for name, entry in spec.config.items():
    if store is None:
      if entry.secret:
        display = "(secret)"
      elif entry.has_default():
        display = f"{entry.default} (default)"
      else:
        display = "(required)"
    else:
      secret, value = store.get_config(name)
      if value is None:
        if entry.has_default():
          display = f"{entry.default} (default)"
        elif entry.optional_secret:
          display = "(not set)"
        else:
          display = "(required)"
      elif secret:
        display = "(secret)"
      else:
        display = value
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
  app_id = spec.app
  title = heading if heading is not None else f"Running {app_id}"
  rows = [
    ("Containers:" if i == 0 else "", line)
    for i, line in enumerate(_container_lines(spec))
  ]

  description = describe(spec, run_data, ctx)
  for i, line in enumerate(route_lines(description.routes)):
    rows.append(("Routes:" if i == 0 else "", line))
  for i, line in enumerate(port_lines(description.ports, ctx.config.link_address)):
    rows.append(("Ports:" if i == 0 else "", line))
  for volume in description.volumes:
    if volume.kind == "data" and not volume.readonly:
      rows.append(("Data:", f"{volume.name}: {_volume_where(volume)}"))

  rows.append(("Logs:", f"kelso logs -f {app_id}"))

  return _format_labeled(title, rows)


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


def _format_labeled(title: str, rows: list[tuple[str, str]]) -> str:
  width = max((len(label) for label, _ in rows if label), default=0)
  width = max(width, LABEL_WIDTH)
  lines = [title]
  for label, value in rows:
    lines.append(f"  {label:<{width}}  {value}")
  return "\n".join(lines)


__all__ = [
  "config_lines",
  "location_receipt",
  "port_lines",
  "published_urls",
  "route_lines",
  "status_receipt",
  "volume_lines",
  "volume_root_lines",
]
