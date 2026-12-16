"""An app's access card: what loading it gives it, shown by the CLI and kelso-ui.

For a bundle, the items read the app's saved settings, so the card shows what
loading it would give it.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from kelso.lib.app_config import resolve_config, resolved_network_mode
from kelso.lib.connections import (
  HttpConnection,
  MountConnection,
  WebConnection,
  network_connections,
  web_rules,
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
  source: tuple[str, ...] = ()


def access_card(spec: AppSpec, ctx: KelsoCtx | None = None) -> tuple[AccessItem, ...]:
  store = ctx.existing_app_store(spec.app) if ctx is not None else None
  mode = resolved_network_mode(spec, store)
  assigned = ctx.kelso_db.list_ports(str(spec.app)) if ctx is not None else {}
  items = [
    *_host_access(spec, store),
    *_outbound(spec, mode, store),
    *_builds(spec, mode),
    *_inbound(spec, mode, assigned),
    *_sign_in(spec),
  ]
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
  decisions = store.list_hosts() if store is not None and mode in PROXIED_MODES else {}
  web = web_rules(network, decisions)
  values = {
    name: resolved.value
    for name, resolved in resolve_config(spec, store).items()
    if not resolved.config.secret and resolved.value is not None
  }

  details: list[str] = []
  chosen: list[AccessItem] = []
  for name, entry in network.items():
    if isinstance(entry, WebConnection):
      # Outside kproxy nothing enforces or logs these hosts.
      if mode in PROXIED_MODES and name in web.listed:
        details.append(f"{name}: {', '.join(web.listed[name])}")
    elif isinstance(entry, HttpConnection):
      address = EnvTemplate(entry.address)
      target = address.safe_substitute(values)
      needs = address.get_identifiers()
      if not all(n in values and values[n] == spec.config[n].default for n in needs):
        details.append(f"{name}: {target}")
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

  if web.allowed_by_you:
    details.append(f"Allowed by you: {', '.join(web.allowed_by_you)}")
  if web.denied_by_you:
    details.append(f"Denied by you: {', '.join(web.denied_by_you)}")

  level, summary = _MODES[mode]
  if mode == "watch" and web.denied_by_you:
    summary = "watch — reaches any host except those denied; kelso logs every host"
  has_http = any(isinstance(entry, HttpConnection) for entry in network.values())
  if mode == "restrict" and not web.allowed_hosts and not has_http:
    summary = "restrict — no outbound network access"
  if mode != spec.network_mode:
    summary += f" (set by you; manifest: {spec.network_mode})"
  return [
    *chosen,
    AccessItem("Outbound", level, summary, tuple(details), _mode_source(spec, mode)),
  ]


# The build runs the bundle's own steps under docker's default network, which
# kproxy does not see: an app set to restrict or ask still builds with full LAN
# and internet access, unlogged.
def _builds(spec: AppSpec, mode: str) -> list[AccessItem]:
  level: Level = "danger" if mode in ("restrict", "ask") else "caution"
  return [
    AccessItem(
      "Build",
      level,
      f"{name}: builds its image here from its own source in {unit.build}; "
      "the build can reach any internet or LAN host, unlogged",
      ("Its network mode does not cover the build.",),
      ("run", name, "build"),
    )
    for name, unit in spec.run_units.items()
    if unit.build is not None
  ]


def _mode_source(spec: AppSpec, mode: str) -> tuple[str, ...]:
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
  items = []
  entries = {name: r.sign_in for name, r in spec.routes.items() if r.sign_in}
  for name, sign_in in entries.items():
    prefix = f"route {name}: " if len(spec.routes) > 1 else ""

    def item(level, summary, *key, prefix=prefix, name=name):
      source = ("sign_in", name, *key)
      return AccessItem("Sign-in", level, prefix + summary, source=source)

    if sign_in.level == "session":
      summary = (
        f"session level — a gateway runs the command {sign_in.command} to start "
        "and end app sessions"
      )
      items.append(item("info", summary))
    elif sign_in.level == "header":
      summary = (
        f"header level — a gateway names the app account in {sign_in.user_header}"
      )
      items.append(item("info", summary))
    for key, says in (
      ("open_paths", "open without gateway sign-in"),
      ("login_paths", "open for the app's own sign-in, throttled by a gateway"),
    ):
      if paths := getattr(sign_in, key):
        items.append(item("caution", f"{says}: {', '.join(paths)}", key))
    if check := sign_in.check:
      carried = ", ".join([*check.headers, *(f"?{q}=" for q in check.query)])
      summary = (
        f"a gateway lets through a request whose {carried} the app accepts at "
        f"{check.path}"
      )
      items.append(item("caution", summary, "check"))
  return items


def _same_port(port: AppPort, saved: Mapping[str, Any]) -> bool:
  declared = (port.run_unit_name, port.container_port, port.proto)
  return declared == (saved["run_unit_name"], saved["container_port"], saved["proto"])
