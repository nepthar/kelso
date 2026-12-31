import json
import logging
from collections.abc import Iterable, Mapping
from typing import Any

from kelso.lib import kproxy
from kelso.lib.app_config import resolved_network_mode
from kelso.lib.apps import AppID
from kelso.lib.compose import compose_env
from kelso.lib.connections import HttpConnection, WebConnection, network_connections
from kelso.lib.docker import DockerError, docker_output
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lists import AppFacts
from kelso.lib.manifest import PROXIED_MODES
from kelso.lib.run_layout import load_run_data
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStateWriter

logger = logging.getLogger("kelso.net")

_ADMIN = ["/kproxy", "admin", "-admin", kproxy.KPROXY_ADMIN_SOCKET]


def kproxy_admin(app: AppID, ctx: KelsoCtx, method: str, path: str, body=None) -> Any:
  cmd = ["compose", "exec", "-T", kproxy.KPROXY_SERVICE, *_ADMIN, method, path]
  if body is not None:
    cmd.append(json.dumps(body))
  try:
    out = docker_output(
      cmd,
      cwd=ctx.loaded_paths(app).run_path,
      env=compose_env(app, ctx),
      timeout=10,
    )
  except DockerError as e:
    raise RuntimeError(
      f"Could not reach {app}'s kproxy: {e.stderr.strip() or e}. "
      f"Is it running? `kelso start {app}`"
    ) from None
  return json.loads(out) if out.strip() else None


def _proxy_running(app: AppID, mode: str, ctx: KelsoCtx) -> bool:
  return mode in PROXIED_MODES and any(
    c.run_unit == kproxy.KPROXY_SERVICE and c.state.lower() == "running"
    for c in ctx.run_state(app).containers
  )


def decide_many(
  spec: AppSpec,
  decisions: Mapping[str, str | None],
  ctx: KelsoCtx,
  store: AppStateWriter,
) -> list[str]:
  named = {}
  for host, verdict in decisions.items():
    if verdict not in ("allow", "deny", None):
      raise ValueError(f"{host}: decide allow, deny, or null to forget")
    named[kproxy.endpoint_name(host)] = verdict
  for name, verdict in named.items():
    store.set_host(name, verdict)
  if named and _proxy_running(spec.app, resolved_network_mode(spec, store), ctx):
    restricted = load_run_data(spec, ctx).restricted
    assert restricted is not None
    kproxy_admin(spec.app, ctx, "PUT", "/rules", kproxy.rules_json(restricted.rules))
  return list(named)


def domain_rows(
  spec: AppSpec,
  stats: Mapping[str, Any],
  pending: Iterable[Mapping[str, Any]],
  decided: Mapping[str, str],
) -> list[dict[str, Any]]:
  waiting: dict[str, set[str]] = {}
  for p in pending:
    waiting.setdefault(p["domain"], set()).update(p.get("hosts") or ())
  web = {}
  http = set()
  for name, entry in network_connections(spec.connections).items():
    match entry:
      case HttpConnection():
        http.add(name)
      case WebConnection(hosts=hosts):
        for host in hosts:
          web[kproxy.endpoint_name(host)] = name
  counted = {
    domain
    for domain, listeners in stats.items()
    if any(listener in ("http", "https") for listener in listeners)
  }
  rows = []
  for domain in sorted(counted | waiting.keys() | web.keys() | decided.keys()):
    total = {
      "conns": 0,
      "allowed": 0,
      "refused": 0,
      "bytes_in": 0,
      "bytes_out": 0,
      "last_seen": "",
    }
    for listener, count in (stats.get(domain) or {}).items():
      if listener not in ("http", "https"):
        continue
      for key in ("conns", "allowed", "bytes_in", "bytes_out"):
        total[key] += count.get(key, 0)
      total["refused"] += count.get("denied", 0)
      total["last_seen"] = max(total["last_seen"], count.get("last_seen", ""))
    listed = _longest_match(web, domain)
    connection = web[listed] if listed else None
    decided_as = _longest_match(decided, domain)
    # A decision replaces the same manifest host, but not a more specific one.
    if listed and decided_as and len(listed) > len(decided_as):
      decided_as = None
    rows.append(
      {
        "domain": domain,
        "verdict": decided[decided_as] if decided_as else None,
        "decided_as": decided_as,
        "listed": domain if domain in http else connection,
        "waiting": domain in waiting,
        "hosts": sorted(waiting.get(domain, ())),
        **total,
      }
    )
  return rows


def net_view(spec: AppSpec, ctx: KelsoCtx) -> dict[str, Any]:
  store = ctx.app_store(spec.app)
  mode = resolved_network_mode(spec, store)
  decided = store.list_hosts()
  stats: Mapping[str, Any] = {}
  pending: list[Any] = []
  waiting_at_stop: list[str] = []
  source = None
  if _proxy_running(spec.app, mode, ctx):
    pending = kproxy_admin(spec.app, ctx, "GET", "/pending") or []
    stats = kproxy_admin(spec.app, ctx, "GET", "/stats") or {}
    source = "live"
  elif mode in PROXIED_MODES and (last := last_run(spec.app, ctx)) is not None:
    stats = last.get("stats") or {}
    waiting_at_stop = list(
      dict.fromkeys(p["domain"] for p in last.get("pending") or [])
    )
    source = "last_run"
  return {
    "network_mode": mode,
    "manifest_mode": spec.network_mode,
    "proxied": mode in PROXIED_MODES,
    "source": source,
    "waiting_at_stop": waiting_at_stop,
    "rows": domain_rows(spec, stats, pending, decided),
  }


def waiting_note(facts: AppFacts, ctx: KelsoCtx) -> str:
  app = facts.observation.app_id
  if not facts.running or not facts.run_data or facts.run_data.network_mode != "ask":
    return ""
  try:
    count = len(
      {p["domain"] for p in (kproxy_admin(app, ctx, "GET", "/pending") or [])}
    )
  except RuntimeError as e:
    logger.debug("%s", e)
    return ""
  if not count:
    return ""
  return f"{count} domain{'s' if count > 1 else ''} waiting: kelso net {app}"


def last_run(app: AppID, ctx: KelsoCtx) -> dict[str, Any] | None:
  path = ctx.loaded_paths(app).run_path / kproxy.KPROXY_RUN_DIR / kproxy.STATS_FILE
  try:
    return json.loads(path.read_text())
  except (OSError, ValueError):
    return None


def _longest_match(rules: Iterable[str], domain: str) -> str | None:
  matches = (rule for rule in rules if domain == rule or domain.endswith("." + rule))
  return max(matches, key=len, default=None)
