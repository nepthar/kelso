"""`kelso dev`: run a bundle from its source, in isolation, under var/dev/<app>."""

import argparse
import logging
import signal
from pathlib import Path

from kelso.cli.base import (
  Refused,
  arg,
  command,
  flag,
  group,
  table,
)
from kelso.cli.config import (
  bind_rows,
  collect,
  list_fields,
  report,
  section,
  set_values,
  typed_values,
)
from kelso.cli.status import net_summary
from kelso.lib import dev
from kelso.lib.apps import AppID
from kelso.lib.bundle import (
  KLSO_MD_SUFFIX,
  KLSO_SUFFIX,
  app_id_from_path,
  is_pathlike,
  load_bundle,
)
from kelso.lib.describe import LABEL_WIDTH
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import generate_missing_config
from kelso.lib.lifecycle.run import DEFAULT_WAIT
from kelso.lib.manifest import PROXIED_MODES
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStore
from kelso.lib.util import same_path

logger = logging.getLogger("kelso.cli")

TARGET = arg("target", metavar="PATH|APP", help="Bundle path or dev app id")

group(
  "dev",
  "Run a bundle in isolated dev mode: start | stop | ps | logs | config | clear",
  metavar="ACTION",
)


def _check_owner(app: AppID, source: Path, ctx: KelsoCtx) -> None:
  owner = dev.dev_owner(app, ctx)
  if owner is not None and not same_path(owner, source):
    raise Refused(
      f"Dev state for {app} belongs to {owner}, not {source}; "
      f"clear it first with `kelso dev clear {app}`"
    )


def _print_traffic(app: AppID, spec: AppSpec, ctx: KelsoCtx) -> None:
  if (seen := dev.dev_traffic(app, spec, ctx)) is not None:
    last, cmd = seen.last_run, dev.DEV_CONFIG_CMD
    print(net_summary(spec, last, seen.decided, seen.mode, config_cmd=cmd))


def _interrupt(signum, frame) -> None:
  raise KeyboardInterrupt


@command(
  "dev start",
  "Start a bundle in dev mode under var/dev/<app>, replacing a running one",
  arg(
    "bundle",
    metavar="PATH",
    help=f"Path to a {KLSO_SUFFIX} folder or {KLSO_MD_SUFFIX} file",
  ),
  flag("--fg", help="Run attached to this terminal; Ctrl-C stops it"),
  arg(
    "--timeout",
    type=float,
    default=DEFAULT_WAIT,
    metavar="SECONDS",
    help=(
      f"How long to wait for the dev app to be healthy (default: {DEFAULT_WAIT}); "
      f"not with --fg"
    ),
  ),
)
def dev_start(args, ctx: KelsoCtx) -> None:
  if not is_pathlike(args.bundle):
    raise ValueError(
      f"`kelso dev start` takes a path to a bundle, not an app id; "
      f"try `kelso dev start ./{args.bundle}{KLSO_SUFFIX}`"
    )
  if args.fg and args.timeout != DEFAULT_WAIT:
    raise ValueError("--timeout waits for a background start; drop it with --fg")
  source = Path(args.bundle).expanduser().resolve()
  app = app_id_from_path(source)
  with dev.dev_locked(ctx, f"dev start {app}"):
    _check_owner(app, source, ctx)
    bundle = load_bundle(source)
    spec = bundle.app_spec()
    store = dev.claim_dev(app, source, ctx)
    generate_missing_config(spec, store)
    request = dev.dev_config_request(spec, store)
    if request.missing():
      how = f"set them with `kelso dev config {source} NAME=VALUE`, then run this again"
      response = collect(request, how)
      if response:
        dev.apply_dev_config(spec, response, store)
    if dev.dev_down(app, ctx):
      logger.info(f"Stopped the dev {app} that was running")
    plan = dev.prepare_dev(bundle, spec, store, ctx)
    if not args.fg:
      dev.dev_up(plan, ctx)
  if not args.fg:
    dev.dev_wait(app, args.timeout)
    print(_receipt(plan, foreground=False))
    return
  print(_receipt(plan, foreground=True))
  signal.signal(signal.SIGTERM, _interrupt)
  try:
    code = dev.dev_run_foreground(plan, ctx)
  finally:
    _print_traffic(app, plan.spec, ctx)
  if code:
    raise SystemExit(code)


@command("dev stop", "Stop a dev app", TARGET)
def dev_stop(args, ctx: KelsoCtx) -> None:
  app, source = dev.resolve_dev_target(args.target, ctx)
  with dev.dev_locked(ctx, f"dev stop {app}"):
    stopped = dev.dev_down(app, ctx)
  if not stopped:
    print(f"Dev {app} is not running")
    return
  print(f"Stopped dev {app}")
  try:
    spec = dev.dev_spec_for(app, source, ctx)
  except ValueError:
    return
  _print_traffic(app, spec, ctx)


@command("dev ps", "List dev apps that have containers")
def dev_ps(args, ctx: KelsoCtx) -> None:
  rows = []
  for app_id, units in sorted(dev.dev_units().items()):
    running = sum(1 for u in units if u.state.lower() == "running")
    if running == len(units):
      unhealthy = any(u.health == "unhealthy" for u in units)
      state = "running (unhealthy)" if unhealthy else "running"
    elif running:
      state = "running (degraded)"
    else:
      state = "finished" if all(u.finished for u in units) else "stopped"
    source = dev.dev_owner(app_id, ctx) or "-"
    rows.append((app_id, f"{state} {running}/{len(units)}", source))
  print(table(rows, ["APP", "STATUS", "SOURCE"]) if rows else "No dev apps running.")


@command(
  "dev logs",
  "Show logs for a dev app",
  TARGET,
  arg(
    "docker_args",
    nargs=argparse.REMAINDER,
    help="Extra arguments passed to `docker compose logs` (e.g. -f, --tail 50)",
  ),
)
def dev_logs(args, ctx: KelsoCtx) -> None:
  app, _ = dev.resolve_dev_target(args.target, ctx)
  dev.dev_logs(app, args.docker_args, ctx)


@command(
  "dev config",
  "View or set dev config, secrets, volumes and network",
  TARGET,
  arg(
    "items",
    nargs="*",
    metavar="NAME[=VALUE]",
    help="A name to print, or NAME=VALUE to set (repeatable)",
  ),
  flag("--edit", "-e", help="Fill in dev config interactively"),
)
def dev_config(args, ctx: KelsoCtx) -> None:
  items = args.items
  if args.edit and items:
    raise ValueError("Give NAME, NAME=VALUE, or --edit, not both")
  app, source = dev.resolve_dev_target(args.target, ctx)
  with dev.dev_locked(ctx, f"dev config {app}"):
    if is_pathlike(args.target):
      assert source is not None
      _check_owner(app, source, ctx)
      store = dev.claim_dev(app, source, ctx)
    else:
      store = dev.dev_store(app, ctx)
    spec = dev.dev_spec_for(app, source, ctx)
    generate_missing_config(spec, store)
    if args.edit:
      how = f"set values with `kelso dev config {args.target} NAME=VALUE`"
      response = collect(dev.dev_config_request(spec, store), how)
      if not response:
        print("No changes")
      else:
        _apply(spec, response, store)
    elif not items:
      _list_config(spec, store, ctx)
    elif any("=" in item for item in items):
      _set_config(spec, items, store)
    elif len(items) == 1:
      _get_config(spec, items[0], store)
    else:
      raise ValueError("Give one NAME to print, or NAME=VALUE pairs to set")


@command("dev clear", "Delete var/dev/<app> (config and dev volumes)", TARGET)
def dev_clear(args, ctx: KelsoCtx) -> None:
  app, _ = dev.resolve_dev_target(args.target, ctx)
  with dev.dev_locked(ctx, f"dev clear {app}"):
    if dev.dev_units().get(app):
      raise Refused(
        f"Dev app {app} still has containers; stop it first with `kelso dev stop {app}`"
      )
    if dev.dev_clear(app, ctx):
      print(f"Cleared dev state for {app} ({dev.dev_dir(app, ctx)})")
    else:
      print(f"No dev state for {app}")


def _no_such(spec: AppSpec, name: str) -> None:
  raise ValueError(
    f"{spec.app} has no dev config named {name!r}; "
    f"`kelso dev config {spec.app}` lists them"
  )


def _apply(spec: AppSpec, response: dict[str, str], store: AppStore) -> None:
  written = dev.apply_dev_config(spec, response, store)
  report(written, dev.dev_config_request(spec, store))


def _set_config(spec: AppSpec, items: list[str], store: AppStore) -> None:
  typed = typed_values(items, f"kelso dev config {spec.app}")
  request = dev.dev_config_request(spec, store)
  values = set_values(spec, request, items, typed, _no_such, inline_secrets=True)
  _apply(spec, values, store)


def _get_config(spec: AppSpec, name: str, store: AppStore) -> None:
  field = dev.dev_config_request(spec, store).field(name)
  if field is None:
    _no_such(spec, name)
  if field.secret:
    _, value = store.get_config(name)
  else:
    value = field.value if field.value is not None else field.default
  if value is None:
    raise SystemExit(1)
  print(value)


def _list_config(spec: AppSpec, store: AppStore, ctx: KelsoCtx) -> None:
  def shown(field) -> str:
    if not field.secret:
      return field.display()
    _, raw = store.get_config(field.name)
    return raw if raw is not None else "(unset)"

  print(f"Dev configuration for: {spec.app}")
  print(f"File: {dev.dev_dir(spec.app, ctx) / 'config.logtab'}")
  list_fields(spec, dev.dev_config_request(spec, store), store, shown)
  section("Host volume binds", bind_rows(spec, store), ["volume_name", "target"])


def _receipt(plan: dev.DevPlan, *, foreground: bool) -> str:
  data, app = plan.run_data, plan.app_id
  rows = [("Source:", str(plan.source)), ("Dev dir:", str(data.run_path.parent))]
  rows += [(f"  {name}:", str(path)) for name, path in plan.mounts.items()]
  if not plan.source.is_dir():
    rows.append(("", "(markdown bundle: edits take effect on the next `dev start`)"))
  elif not plan.mounts:
    rows.append(("", "(no app volumes: nothing is mounted from it)"))
  for i, (name, route) in enumerate(sorted(data.routes.items())):
    bound = f"{route.scheme}://{dev.DEV_BIND}:{route.host_port}"
    url = data.route_urls.get(name, bound)
    line = f"{name}: {route.run_unit_name}:{route.container_port} <- {url}"
    rows.append(("Routes:" if i == 0 else "", line))
  for i, (name, port) in enumerate(sorted(data.ports.items())):
    proto = f"/{port.proto}" if port.proto == "udp" else ""
    line = (
      f"{name}: {port.run_unit_name}:{port.container_port}{proto} "
      f"<- {dev.DEV_BIND}:{port.host_port}"
    )
    rows.append(("Ports:" if i == 0 else "", line))
  if (mode := data.network_mode) in PROXIED_MODES:
    listed = f"{mode}: the domains it reaches are listed when it stops"
    rows.append(("Network:", listed))
  width = max(LABEL_WIDTH, *(len(label) for label, _ in rows))
  how = "ctrl-c to stop" if foreground else f"running; `kelso dev stop {app}` to stop"
  lines = [f"Dev {app} ({how})"]
  return "\n".join(lines + [f"  {label:<{width}}  {value}" for label, value in rows])
