"""An app's access card: what loading it gives it, shown by the CLI and kelso-ui.

One item per thing the operator might object to, most dangerous first. When the
app has saved settings (network mode, host binds, config), the items read them,
so the card for a bundle shows what loading it would give it.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from kelso.lib.connections import (
  HttpConnection,
  MountConnection,
  WebConnection,
  network_connections,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import PROXIED_MODES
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
_BADGES: dict[Level, str] = {
  "danger": "[DANGER]",
  "caution": "[caution]",
  "info": "[info]",
}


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
    *_sign_in(spec),
  ]
  # A stable sort keeps the category order within each level.
  return tuple(sorted(items, key=lambda item: _LEVELS.index(item.level)))


def access_view(spec: AppSpec, ctx: KelsoCtx | None = None) -> list[dict[str, Any]]:
  return [
    {
      "category": p.category,
      "level": p.level,
      "summary": p.summary,
      "details": list(p.details),
      "source": list(p.source),
    }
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


def _sign_in(spec: AppSpec) -> list[AccessItem]:
  sign_in = spec.sign_in
  if sign_in is None:
    return []
  items = []
  if sign_in.level == "session":
    summary = (
      f"session level — a gateway runs the command {sign_in.command} to start "
      "and end app sessions"
    )
    items.append(AccessItem("Sign-in", "info", summary, source=("sign_in",)))
  elif sign_in.level == "header":
    summary = f"header level — a gateway names the app account in {sign_in.user_header}"
    items.append(AccessItem("Sign-in", "info", summary, source=("sign_in",)))
  if sign_in.open_paths:
    paths = ", ".join(sign_in.open_paths)
    summary = f"open without gateway sign-in: {paths}"
    items.append(
      AccessItem("Sign-in", "caution", summary, source=("sign_in", "open_paths"))
    )
  return items


def _same_port(port: AppPort, saved: Mapping[str, Any]) -> bool:
  declared = (port.run_unit_name, port.container_port, port.proto)
  return declared == (saved["run_unit_name"], saved["container_port"], saved["proto"])
