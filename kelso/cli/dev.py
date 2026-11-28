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
from kelso.lib.bundle import (
  KLSO_MD_SUFFIX,
  KLSO_SUFFIX,
  app_id_from_path,
  is_pathlike,
  load_bundle,
)
from kelso.lib.configflow import EMPTY_CONFIG_RESPONSE, ConfigResponse
from kelso.lib.configflow.app import NETWORK_FIELD
from kelso.lib.crypto import DevCryptoEngine
from kelso.lib.docker import load_dev_run_unit_status
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import (
  DevPlan,
  apply_dev_config,
  dev_clear,
  dev_config_request,
  dev_is_running,
  dev_last_run,
  dev_logs,
  dev_ps,
  dev_spec_for,
  dev_start,
  dev_stop,
  dev_store,
  generate_dev_defaults,
  prepare_dev,
  resolve_dev_target,
)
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
    help="Start or restart a bundle in dev mode under var/dev/<app>",
  )
  start.add_argument(
    "bundle",
    metavar="PATH",
    help=f"Path to a {KLSO_SUFFIX} folder or {KLSO_MD_SUFFIX} file",
  )
  start.add_argument(
    "--fg",
    action="store_true",
    help="Run in the foreground and stop containers on Ctrl-C",
  )
  start.add_argument(
    "--timeout",
    type=float,
    default=DEFAULT_WAIT,
    metavar="SECONDS",
    help=f"How long to wait for the dev app to be healthy (default: {DEFAULT_WAIT})",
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

  stop = sub.add_parser("stop", help="Stop a running dev app")
  stop.add_argument("target", metavar="PATH|APP", help="Bundle path or dev app id")
  stop.set_defaults(func=run_stop)

  ps = sub.add_parser("ps", help="List running dev apps from Docker")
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
    "config",
    help="View or set dev config, secrets (stored as secret(...)), volumes and network",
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
  source = Path(args.bundle).expanduser().resolve()
  app = app_id_from_path(source)
  _check_dev_conflict(app, source, ctx)
  if not args.allow_compose and not confirm_compose_warnings(app, source):
    print("Nothing started.")
    return

  spec = load_bundle(source).app_spec()
  generate_dev_defaults(spec, ctx)
  _fill_missing_config(spec, source, ctx)

  plan = prepare_dev(source, ctx)
  if args.fg:
    print(_receipt(plan, ctx, foreground=True))
    signal.signal(signal.SIGTERM, _interrupt)
    try:
      code = dev_start(plan, ctx, foreground=True, wait=args.timeout)
    finally:
      if plan.run_data.network_mode in PROXIED_MODES:
        last = dev_last_run(app, ctx)
        if last is not None:
          decided = dev_store(app, ctx).list_hosts()
          print(
            summary(
              plan.spec,
              last,
              decided,
              plan.run_data.network_mode,
              config_cmd="kelso dev config",
            )
          )
    if code:
      raise SystemExit(code)
    return

  dev_start(plan, ctx, foreground=False, wait=args.timeout)
  print(_receipt(plan, ctx, foreground=False))


def run_stop(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app, source = resolve_dev_target(args.target, ctx)
  result = dev_stop(app, source, ctx)
  print(f"Stopped dev {app}")
  if (
    result.spec is not None
    and result.network_mode in PROXIED_MODES
    and result.last_run is not None
  ):
    print(
      summary(
        result.spec,
        result.last_run,
        result.decided,
        result.network_mode,
        config_cmd="kelso dev config",
      )
    )


def run_ps(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  apps = dev_ps()
  if not apps:
    print("No dev apps running.")
    return
  rows = []
  for app_id, units in sorted(apps.items()):
    running = sum(1 for u in units if u.state.lower() == "running")
    source = next((u.dev_source for u in units if u.dev_source), "-")
    if running == len(units):
      unhealthy = any(u.health == "unhealthy" for u in units)
      state = "running (unhealthy)" if unhealthy else "running"
    elif running:
      state = "running (degraded)"
    elif all(u.finished for u in units):
      state = "finished"
    else:
      state = "stopped"
    rows.append((app_id, f"{state} {running}/{len(units)}", source))
  print(tabulate(rows, headers=["APP", "STATUS", "SOURCE"], tablefmt="simple"))


def run_logs(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app, _ = resolve_dev_target(args.target, ctx)
  dev_logs(app, args.docker_args, ctx)


def run_config(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app, source = resolve_dev_target(args.target, ctx)
  spec = dev_spec_for(app, source, ctx)
  generate_dev_defaults(spec, ctx)
  if source is not None:
    dev_store(app, ctx).set_meta("source", str(source))

  if args.edit and args.items:
    raise ValueError("Give NAME, NAME=VALUE, or --edit, not both")

  if args.edit:
    request = dev_config_request(spec, ctx)
    response = collect(
      request, f"set values with `kelso dev config {args.target} NAME=VALUE`"
    )
    if response == EMPTY_CONFIG_RESPONSE:
      print("No changes")
      return
    written = apply_dev_config(spec, response, ctx)
    _report(written, spec, ctx)
    return

  if not args.items:
    _list_config(spec, ctx)
    return

  if any("=" in item for item in args.items):
    _set_config(spec, args.items, ctx)
    return

  if len(args.items) == 1:
    _get_config(spec, args.items[0], ctx)
    return

  raise ValueError("Give one NAME to print, or NAME=VALUE pairs to set")


def run_clear(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app, _ = resolve_dev_target(args.target, ctx)
  if dev_is_running(app):
    raise Refused(
      f"Dev app {app} is still running; stop it first with `kelso dev stop {app}`"
    )
  if dev_clear(app, ctx):
    print(f"Cleared dev state for {app} ({ctx.config.dev_app_path(app)})")
  else:
    print(f"No dev state for {app}")


def _check_dev_conflict(app, source: Path, ctx: KelsoCtx) -> None:
  units = load_dev_run_unit_status().get(app, ())
  running = [u for u in units if u.state.lower() == "running"]
  if running:
    other = next((u.dev_source for u in running if u.dev_source), "")
    if not other or not same_path(Path(other), source):
      from_note = f" from {other}" if other else ""
      raise Refused(
        f"Dev app {app} is already running{from_note}; "
        f"stop it first with `kelso dev stop {app}`"
      )
  cfg = ctx.config.dev_app_path(app) / "config.logtab"
  if cfg.is_file():
    saved = AppStore.from_path(cfg, DevCryptoEngine()).get_meta("source")
    if isinstance(saved, str) and saved and not same_path(Path(saved), source):
      raise Refused(
        f"Dev state for {app} belongs to {saved}, not {source}; "
        f"clear it first with `kelso dev clear {app}`"
      )


def _interrupt(signum, frame) -> None:
  raise KeyboardInterrupt


def _fill_missing_config(spec: AppSpec, source: Path, ctx: KelsoCtx) -> None:
  request = dev_config_request(spec, ctx)
  if not request.missing():
    return
  response = collect(
    request,
    f"set them with `kelso dev config {source} NAME=VALUE`, then run this again",
  )
  if response != EMPTY_CONFIG_RESPONSE:
    apply_dev_config(spec, response, ctx)


def _set_config(spec: AppSpec, items: list[str], ctx: KelsoCtx) -> None:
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

  request = dev_config_request(spec, ctx)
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

  written = apply_dev_config(spec, ConfigResponse(values=values), ctx)
  _report(written, spec, ctx)


def _get_config(spec: AppSpec, name: str, ctx: KelsoCtx) -> None:
  request = dev_config_request(spec, ctx)
  field = request.field(name)
  if field is None:
    raise ValueError(
      f"{spec.app} has no dev config named {name!r}; "
      f"`kelso dev config {spec.app}` lists them"
    )
  if field.secret:
    _, value = dev_store(spec.app, ctx).get_config(name)
    if value is None:
      raise SystemExit(1)
    print(f"secret({value})")
  elif field.value is not None:
    print(field.value)
  elif field.default is not None:
    print(field.default)
  else:
    raise SystemExit(1)


def _list_config(spec: AppSpec, ctx: KelsoCtx) -> None:
  store = dev_store(spec.app, ctx)
  request = dev_config_request(spec, ctx)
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
        shown = f"secret({raw})" if raw is not None else "(unset)"
      else:
        shown = f.display()
      rows.append([f.name, shown, f.desc])
    if rows:
      print("")
      print(f"{title}:")
      print(tabulate(rows, headers=["name", "value", "description"], tablefmt="simple"))

  host = [(n, v) for n, v in spec.volumes.items() if v.kind == "host"]
  if host:
    binds = store.list_binds()
    rows = [[n, binds.get(n) or "(not bound)"] for n, _ in host]
    print("")
    print("Host volume binds:")
    print(tabulate(rows, headers=["volume_name", "target"], tablefmt="simple"))


def _report(written: list[str], spec: AppSpec, ctx: KelsoCtx) -> None:
  print(f"Set {', '.join(written)}" if written else "No changes")
  missing = dev_config_request(spec, ctx).missing()
  print(
    f"Still needs: {', '.join(missing)}" if missing else "All required config is set"
  )


def _receipt(plan: DevPlan, ctx: KelsoCtx, *, foreground: bool) -> str:
  rows: list[tuple[str, str]] = [
    ("Source:", str(plan.source)),
    ("Dev dir:", str(plan.dev_dir)),
  ]
  for name, path in plan.mounts.items():
    rows.append((f"  {name}:", str(path)))
  if not plan.source.is_dir():
    rows.append(("", "(markdown bundle: edits take effect on the next `dev start`)"))
  elif not plan.mounts:
    rows.append(("", "(no app volumes: nothing is mounted from it)"))

  for i, (name, route) in enumerate(sorted(plan.run_data.routes.items())):
    url = plan.run_data.route_urls.get(
      name, f"{route.scheme}://{ctx.config.link_address}:{route.host_port}"
    )
    line = f"{name}: {route.run_unit_name}:{route.container_port} <- {url}"
    rows.append(("Routes:" if i == 0 else "", line))

  for i, (name, port) in enumerate(sorted(plan.run_data.ports.items())):
    proto = f"/{port.proto}" if port.proto == "udp" else ""
    line = (
      f"{name}: {port.run_unit_name}:{port.container_port}{proto} "
      f"<- {ctx.config.link_address}:{port.host_port}"
    )
    rows.append(("Ports:" if i == 0 else "", line))

  mode = plan.run_data.network_mode
  if mode in PROXIED_MODES:
    rows.append(
      ("Network:", f"{mode}: the domains it reaches are listed when it stops")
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
