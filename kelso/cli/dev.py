import argparse
import logging
import signal
from pathlib import Path

from tabulate import tabulate

from kelso.cli.configform import collect
from kelso.cli.confirm import Refused
from kelso.cli.kv import parse_kv, read_secret
from kelso.cli.load import confirm_compose_warnings
from kelso.cli.net import summary
from kelso.lib.apps import AppID
from kelso.lib.bundle import (
  KLSO_MD_SUFFIX,
  KLSO_SUFFIX,
  app_id_from_path,
  is_pathlike,
  load_bundle,
)
from kelso.lib.configflow import EMPTY_CONFIG_RESPONSE, ConfigResponse
from kelso.lib.configflow.app import NETWORK_FIELD
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import (
  DevPlan,
  apply_dev_config,
  claim_dev,
  dev_clear,
  dev_config_request,
  dev_down,
  dev_locked,
  dev_logs,
  dev_owner,
  dev_run_foreground,
  dev_spec_for,
  dev_store,
  dev_traffic,
  dev_units,
  dev_up,
  dev_wait,
  generate_missing_config,
  prepare_dev,
  resolve_dev_target,
)
from kelso.lib.lifecycle.dev import DEV_BIND, DEV_CONFIG_CMD
from kelso.lib.lifecycle.updown import DEFAULT_WAIT
from kelso.lib.manifest import PROXIED_MODES
from kelso.lib.receipt import LABEL_WIDTH
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStore
from kelso.lib.util import same_path

logger = logging.getLogger("kelso.cli")

FROM_STDIN = "-"


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "dev",
    help="Run a bundle in isolated dev mode: start | stop | ps | logs | config | clear",
  )
  parser.set_defaults(func=lambda args, ctx: parser.print_help())
  sub = parser.add_subparsers(dest="dev_action", metavar="ACTION")

  start = sub.add_parser(
    "start",
    help="Start a bundle in dev mode under var/dev/<app>, replacing a running one",
  )
  start.add_argument(
    "bundle",
    metavar="PATH",
    help=f"Path to a {KLSO_SUFFIX} folder or {KLSO_MD_SUFFIX} file",
  )
  start.add_argument(
    "--fg",
    action="store_true",
    help="Run attached to this terminal; Ctrl-C stops it",
  )
  start.add_argument(
    "--timeout",
    type=float,
    default=DEFAULT_WAIT,
    metavar="SECONDS",
    help=(
      f"How long to wait for the dev app to be healthy (default: {DEFAULT_WAIT}); "
      f"not with --fg"
    ),
  )
  start.add_argument(
    "--allow-compose",
    action="store_true",
    help=(
      "Go ahead although the manifest sets compose keys kelso does not model; "
      "the operator should review them first"
    ),
  )
  start.set_defaults(func=run_start)

  stop = sub.add_parser("stop", help="Stop a dev app")
  stop.add_argument("target", metavar="PATH|APP", help="Bundle path or dev app id")
  stop.set_defaults(func=run_stop)

  ps = sub.add_parser("ps", help="List dev apps that have containers")
  ps.set_defaults(func=run_ps)

  logs = sub.add_parser("logs", help="Show logs for a dev app")
  logs.add_argument("target", metavar="PATH|APP", help="Bundle path or dev app id")
  logs.add_argument(
    "docker_args",
    nargs=argparse.REMAINDER,
    help="Extra arguments passed to `docker compose logs` (e.g. -f, --tail 50)",
  )
  logs.set_defaults(func=run_logs)

  cfg = sub.add_parser(
    "config", help="View or set dev config, secrets, volumes and network"
  )
  cfg.add_argument("target", metavar="PATH|APP", help="Bundle path or dev app id")
  cfg.add_argument(
    "items",
    nargs="*",
    metavar="NAME[=VALUE]",
    help="A name to print, or NAME=VALUE to set (repeatable)",
  )
  cfg.add_argument(
    "--edit",
    "-e",
    action="store_true",
    help="Fill in dev config interactively",
  )
  cfg.set_defaults(func=run_config)

  clear = sub.add_parser("clear", help="Delete var/dev/<app> (config and dev volumes)")
  clear.add_argument("target", metavar="PATH|APP", help="Bundle path or dev app id")
  clear.set_defaults(func=run_clear)


def run_start(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if not is_pathlike(args.bundle):
    raise ValueError(
      f"`kelso dev start` takes a path to a bundle, not an app id; "
      f"try `kelso dev start ./{args.bundle}{KLSO_SUFFIX}`"
    )
  if args.fg and args.timeout != DEFAULT_WAIT:
    raise ValueError("--timeout waits for a background start; drop it with --fg")
  source = Path(args.bundle).expanduser().resolve()
  app = app_id_from_path(source)
  with dev_locked(ctx, f"dev start {app}"):
    _check_owner(app, source, ctx)
    if not args.allow_compose and not confirm_compose_warnings(app, source):
      print("Nothing started.")
      return
    store = claim_dev(app, source, ctx)
    bundle = load_bundle(source)
    spec = bundle.app_spec()
    generate_missing_config(spec, store)
    _fill_missing_config(spec, source, store, ctx)
    if dev_down(app, ctx):
      logger.info(f"Stopped the dev {app} that was running")
    plan = prepare_dev(bundle, spec, store, ctx)
    if not args.fg:
      dev_up(plan, ctx)

  if not args.fg:
    dev_wait(app, args.timeout)
    print(_receipt(plan, foreground=False))
    return

  print(_receipt(plan, foreground=True))
  signal.signal(signal.SIGTERM, _interrupt)
  try:
    code = dev_run_foreground(plan, ctx)
  finally:
    _print_traffic(app, plan.spec, ctx)
  if code:
    raise SystemExit(code)


def run_stop(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app, source = resolve_dev_target(args.target, ctx)
  with dev_locked(ctx, f"dev stop {app}"):
    stopped = dev_down(app, ctx)
  if not stopped:
    print(f"Dev {app} is not running")
    return
  print(f"Stopped dev {app}")
  try:
    spec = dev_spec_for(app, source, ctx)
  except ValueError:
    return
  _print_traffic(app, spec, ctx)


def run_ps(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = dev_units()
  if not apps:
    print("No dev apps running.")
    return
  rows = []
  for app_id, units in sorted(apps.items()):
    running = sum(1 for u in units if u.state.lower() == "running")
    if running == len(units):
      unhealthy = any(u.health == "unhealthy" for u in units)
      state = "running (unhealthy)" if unhealthy else "running"
    elif running:
      state = "running (degraded)"
    elif all(u.finished for u in units):
      state = "finished"
    else:
      state = "stopped"
    source = dev_owner(app_id, ctx)
    rows.append((app_id, f"{state} {running}/{len(units)}", source or "-"))
  print(tabulate(rows, headers=["APP", "STATUS", "SOURCE"], tablefmt="simple"))


def run_logs(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app, _ = resolve_dev_target(args.target, ctx)
  dev_logs(app, args.docker_args, ctx)


def run_config(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.edit and args.items:
    raise ValueError("Give NAME, NAME=VALUE, or --edit, not both")
  app, source = resolve_dev_target(args.target, ctx)
  with dev_locked(ctx, f"dev config {app}"):
    if is_pathlike(args.target):
      assert source is not None
      _check_owner(app, source, ctx)
      store = claim_dev(app, source, ctx)
    else:
      store = dev_store(app, ctx)
    spec = dev_spec_for(app, source, ctx)
    generate_missing_config(spec, store)

    if args.edit:
      request = dev_config_request(spec, store, ctx.config)
      response = collect(
        request, f"set values with `kelso dev config {args.target} NAME=VALUE`"
      )
      if response == EMPTY_CONFIG_RESPONSE:
        print("No changes")
        return
      _report(apply_dev_config(spec, response, store, ctx.config), spec, store, ctx)
    elif not args.items:
      _list_config(spec, store, ctx)
    elif any("=" in item for item in args.items):
      _set_config(spec, args.items, store, ctx)
    elif len(args.items) == 1:
      _get_config(spec, args.items[0], store, ctx)
    else:
      raise ValueError("Give one NAME to print, or NAME=VALUE pairs to set")


def run_clear(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app, _ = resolve_dev_target(args.target, ctx)
  with dev_locked(ctx, f"dev clear {app}"):
    if dev_units().get(app):
      raise Refused(
        f"Dev app {app} still has containers; stop it first with `kelso dev stop {app}`"
      )
    if dev_clear(app, ctx):
      print(f"Cleared dev state for {app} ({ctx.config.dev_app_path(app)})")
    else:
      print(f"No dev state for {app}")


def _check_owner(app: AppID, source: Path, ctx: KelsoCtx) -> None:
  owner = dev_owner(app, ctx)
  if owner is not None and not same_path(owner, source):
    raise Refused(
      f"Dev state for {app} belongs to {owner}, not {source}; "
      f"clear it first with `kelso dev clear {app}`"
    )


def _interrupt(signum, frame) -> None:
  raise KeyboardInterrupt


def _print_traffic(app: AppID, spec: AppSpec, ctx: KelsoCtx) -> None:
  traffic = dev_traffic(app, spec, ctx)
  if traffic is not None:
    print(
      summary(
        spec,
        traffic.last_run,
        traffic.decided,
        traffic.mode,
        config_cmd=DEV_CONFIG_CMD,
      )
    )


def _fill_missing_config(
  spec: AppSpec, source: Path, store: AppStore, ctx: KelsoCtx
) -> None:
  request = dev_config_request(spec, store, ctx.config)
  if not request.missing():
    return
  response = collect(
    request,
    f"set them with `kelso dev config {source} NAME=VALUE`, then run this again",
  )
  if response != EMPTY_CONFIG_RESPONSE:
    apply_dev_config(spec, response, store, ctx.config)


def _set_config(
  spec: AppSpec, items: list[str], store: AppStore, ctx: KelsoCtx
) -> None:
  pairs = [parse_kv(item, "NAME=VALUE") for item in items]
  names = [name for name, _ in pairs]
  if repeated := sorted({n for n in names if names.count(n) > 1}):
    raise ValueError(f"{', '.join(repeated)} given more than once")

  typed_names = [name for name, value in pairs if value == FROM_STDIN]
  if len(typed_names) > 1:
    raise ValueError(
      "Only one NAME=- per call, since there is one stdin; "
      f"`kelso dev config {spec.app} --edit` sets several"
    )
  typed = {name: read_secret(name) for name in typed_names}

  request = dev_config_request(spec, store, ctx.config)
  values = {}
  for name, value in pairs:
    if request.field(name) is None:
      raise ValueError(
        f"{spec.app} has no dev config named {name!r}; "
        f"`kelso dev config {spec.app}` lists them"
      )
    value = typed.get(name, value)
    if name == NETWORK_FIELD and value == "default":
      value = spec.network_mode
    values[name] = value

  written = apply_dev_config(spec, ConfigResponse(values=values), store, ctx.config)
  _report(written, spec, store, ctx)


def _get_config(spec: AppSpec, name: str, store: AppStore, ctx: KelsoCtx) -> None:
  field = dev_config_request(spec, store, ctx.config).field(name)
  if field is None:
    raise ValueError(
      f"{spec.app} has no dev config named {name!r}; "
      f"`kelso dev config {spec.app}` lists them"
    )
  if field.secret:
    _, value = store.get_config(name)
  else:
    value = field.value if field.value is not None else field.default
  if value is None:
    raise SystemExit(1)
  print(value)


def _list_config(spec: AppSpec, store: AppStore, ctx: KelsoCtx) -> None:
  request = dev_config_request(spec, store, ctx.config)
  mode = store.get_network_mode()
  mode_note = (
    f"{mode} (set by you; the manifest says {spec.network_mode})"
    if mode
    else spec.network_mode
  )
  print(f"Dev configuration for: {spec.app}")
  print(f"File: {ctx.config.dev_app_path(spec.app) / 'config.logtab'}")
  print(f"Network: {mode_note}")
  for title, fields in request.groups():
    rows = []
    for f in fields:
      if "." in f.name:
        continue
      if f.secret:
        _, raw = store.get_config(f.name)
        shown = raw if raw is not None else "(unset)"
      else:
        shown = f.display()
      rows.append([f.name, shown, f.desc])
    if rows:
      print("")
      print(f"{title}:")
      print(tabulate(rows, headers=["name", "value", "description"], tablefmt="simple"))

  host = [n for n, v in spec.volumes.items() if v.kind == "host"]
  if host:
    binds = store.list_binds()
    rows = [[n, binds.get(n) or "(not bound)"] for n in host]
    print("")
    print("Host volume binds:")
    print(tabulate(rows, headers=["volume_name", "target"], tablefmt="simple"))


def _report(written: list[str], spec: AppSpec, store: AppStore, ctx: KelsoCtx) -> None:
  print(f"Set {', '.join(written)}" if written else "No changes")
  missing = dev_config_request(spec, store, ctx.config).missing()
  print(
    f"Still needs: {', '.join(missing)}" if missing else "All required config is set"
  )


def _receipt(plan: DevPlan, *, foreground: bool) -> str:
  rows: list[tuple[str, str]] = [
    ("Source:", str(plan.source)),
    ("Dev dir:", str(plan.run_data.run_path.parent)),
  ]
  for name, path in plan.mounts.items():
    rows.append((f"  {name}:", str(path)))
  if not plan.source.is_dir():
    rows.append(("", "(markdown bundle: edits take effect on the next `dev start`)"))
  elif not plan.mounts:
    rows.append(("", "(no app volumes: nothing is mounted from it)"))

  for i, (name, route) in enumerate(sorted(plan.run_data.routes.items())):
    url = plan.run_data.route_urls.get(
      name, f"{route.scheme}://{DEV_BIND}:{route.host_port}"
    )
    line = f"{name}: {route.run_unit_name}:{route.container_port} <- {url}"
    rows.append(("Routes:" if i == 0 else "", line))

  for i, (name, port) in enumerate(sorted(plan.run_data.ports.items())):
    proto = f"/{port.proto}" if port.proto == "udp" else ""
    line = (
      f"{name}: {port.run_unit_name}:{port.container_port}{proto} "
      f"<- {DEV_BIND}:{port.host_port}"
    )
    rows.append(("Ports:" if i == 0 else "", line))

  if plan.run_data.network_mode in PROXIED_MODES:
    rows.append(
      (
        "Network:",
        f"{plan.run_data.network_mode}: the domains it reaches are listed when "
        f"it stops",
      )
    )

  width = max(LABEL_WIDTH, max(len(label) for label, _ in rows))
  heading = (
    f"Dev {plan.app_id} (ctrl-c to stop)"
    if foreground
    else f"Dev {plan.app_id} (running; `kelso dev stop {plan.app_id}` to stop)"
  )
  lines = [heading]
  lines.extend(f"  {label:<{width}}  {value}" for label, value in rows)
  return "\n".join(lines)
