from collections.abc import Mapping, Sequence

from kelso.lib.access import access_card, format_access_card
from kelso.lib.app_config import resolve_config, resolve_value
from kelso.lib.backup import DEV_BACKUP_NOTE
from kelso.lib.config import Config
from kelso.lib.configflow.app import config_fields
from kelso.lib.describe import AppDescription, PortFact, VolumeFact, describe
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import AppRunData
from kelso.lib.spec import AppSpec

LABEL_WIDTH = len("Containers:")


def published_urls(spec: AppSpec, run_data: AppRunData, ctx: KelsoCtx) -> list[str]:
  description = describe(spec, run_data, ctx)
  return [
    url for route in description.routes for url in description.provider_urls(route)
  ]


def route_lines(description: AppDescription) -> list[str]:
  lines: list[str] = []
  for fact in description.routes:
    where = fact.host_url or "(no host port allocated)"
    declared = fact.route
    line = f"{declared.route_name}: {declared.run_unit_name}:{declared.container_port} <- {where}"
    urls = description.provider_urls(fact)
    if urls:
      line += f" <- {', '.join(urls)}"
    if declared.admin:
      line += " (admin)"
    lines.append(line)
  return lines


def port_lines(ports: Sequence[PortFact], host: str) -> list[str]:
  lines: list[str] = []
  for fact in ports:
    port = fact.port
    host_port = fact.host_port
    if host_port is None and not port.needs_allocation:
      host_port = port.host_port
    where = "(no host port allocated)" if host_port is None else f"{host}:{host_port}"
    lines.append(
      f"{port.name}: {port.run_unit_name}:{port.container_port}/{port.proto} <- {where}"
    )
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
      line = f"{volume.name} ({kind}): {where}"
      if backup := volume.backup:
        state = "Included in backup" if backup.included else "Excluded from backup"
        line += f" [{state} — {backup.reason}]"
      lines.append(line)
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
  for i, line in enumerate(route_lines(description)):
    rows.append(("Routes:" if i == 0 else "", line))
  for i, line in enumerate(port_lines(description.ports, ctx.config.link_address)):
    rows.append(("Ports:" if i == 0 else "", line))
  for volume in description.volumes:
    if volume.kind == "data" and not volume.readonly:
      rows.append(("Data:", f"{volume.name}: {_volume_where(volume)}"))

  if description.dev:
    rows.append(("Backup:", DEV_BACKUP_NOTE))
  rows.append(("Logs:", f"kelso logs -f {app_id}"))

  return "\n".join([title, *(_labeled_line(label, value) for label, value in rows)])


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
    lines += _labeled_block("Routes:", route_lines(description))
    if description.publication_error:
      notes += (
        f"Route publication failed at the last start: {description.publication_error.rstrip('.')}. "
        f"After fixing the problem, retry with `kelso start {app_id}`.",
      )
  elif spec.routes:
    subdomain = resolve_value(spec, ctx.existing_app_store(spec.app), "subdomain")
    if subdomain.value:
      lines.append(_labeled_line("Routes:", f"subdomain={subdomain.value}"))

  if not full and description.dev:
    lines.append(_labeled_line("Backup:", DEV_BACKUP_NOTE))
  if full:
    card = format_access_card(
      access_card(spec, ctx), heading="  Access Card", indent="    "
    )
    lines += ["", card, ""]
    lines += _labeled_block("Volumes:", volume_lines(description.volumes))
    if description.backup_note:
      lines.append(_labeled_line("Backup:", description.backup_note))
    values = run_data.config_values if run_data else resolve_config(spec, None)
    lines += _labeled_block(
      "Config:", [f"{f.name}: {f.display()}" for f in config_fields(spec, values)]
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
  lines += [f"{n}: {s}" for n, s in (doing or {}).items() if n not in spec.run_units]
  return lines


def _labeled_block(label: str, values: Sequence[str]) -> list[str]:
  return [_labeled_line(label if i == 0 else "", v) for i, v in enumerate(values)]


def _labeled_line(label: str, value: str) -> str:
  return f"  {label:<{LABEL_WIDTH}}  {value}"


__all__ = [
  "location_receipt",
  "port_lines",
  "published_urls",
  "route_lines",
  "status_receipt",
  "volume_lines",
  "volume_root_lines",
]
