import argparse
import logging
import signal
from pathlib import Path

from tabulate import tabulate

from kelso.cli.config import configure, read_typed
from kelso.cli.configform import collect
from kelso.cli.confirm import Refused
from kelso.cli.net import summary
from kelso.cli.ps import status_text
from kelso.lib.apps import AppID
from kelso.lib.bundle import (
  KLSO_MD_SUFFIX,
  KLSO_SUFFIX,
  app_id_from_path,
  is_pathlike,
  load_bundle,
)
from kelso.lib.configflow import EMPTY_CONFIG_RESPONSE
from kelso.lib.configflow.app import app_config_request, apply_app_config
from kelso.lib.describe import describe
from kelso.lib.dev import (
  dev_app_id,
  dev_clear,
  dev_ctx,
  dev_foreground,
  dev_spec,
  dev_start,
  dev_stop,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import LoadResult, generate_missing_config, logs
from kelso.lib.lifecycle.run import DEFAULT_WAIT, ensure_ready
from kelso.lib.net import last_run
from kelso.lib.receipt import format_labeled, port_lines, route_lines
from kelso.lib.run_layout import network_mode
from kelso.lib.spec import PROXIED_MODES, AppSpec
from kelso.lib.util import same_path

logger = logging.getLogger("kelso.cli")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "dev",
    help="Run a bundle in isolated dev mode: start | stop | ps | logs | config | clear",
  )
  parser.set_defaults(func=lambda args, ctx: parser.print_help())
  sub = parser.add_subparsers(dest="dev_action", metavar="ACTION")

  start = sub.add_parser(
    "start",
    help="Start a bundle in dev mode under var/dev, replacing a running one",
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

  clear = sub.add_parser("clear", help="Delete a dev app's config and dev volumes")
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
  dev = dev_ctx(ctx)
  with dev.locked(f"dev start {app}", app):
    _check_owner(app, source, dev)
    spec = load_bundle(source).app_spec()
    _claim(app, source, dev)
    generate_missing_config(spec, dev.app_store(app))
    _fill_missing_config(spec, source, dev)
    result = dev_start(app, source, dev, foreground=args.fg)

  if not args.fg:
    logs_cmd = f"kelso dev logs {app}"
    ensure_ready(app, wait=args.timeout, loader=dev.unit_status, logs_cmd=logs_cmd)
    print(_receipt(result, source, dev, foreground=False))
    return

  print(_receipt(result, source, dev, foreground=True))
  signal.signal(signal.SIGTERM, _interrupt)
  try:
    code = dev_foreground(app, dev)
  finally:
    _print_traffic(app, dev)
  if code:
    raise SystemExit(code)


def run_stop(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  dev = dev_ctx(ctx)
  app = dev_app_id(args.target, dev)
  if not dev_stop(app, dev):
    print(f"Dev {app} is not running")
    return
  print(f"Stopped dev {app}")
  _print_traffic(app, dev)


def run_ps(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  dev = dev_ctx(ctx)
  rows = []
  for observation in dev.observations():
    if not observation.containers:
      continue
    app = observation.app_id
    state = f"{status_text(observation, _loaded_spec(app, dev))} "
    state += f"{observation.running_count}/{len(observation.containers)}"
    rows.append((app, state, dev.loaded_origin(app) or "-"))
  if not rows:
    print("No dev apps running.")
    return
  print(tabulate(rows, headers=["APP", "STATUS", "SOURCE"], tablefmt="simple"))


def run_logs(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  dev = dev_ctx(ctx)
  app = dev_app_id(args.target, dev)
  if not dev.loaded_paths(app).compose_path.is_file():
    raise ValueError(f"Dev app {app} has never started; `kelso dev start` it first")
  logs(app, args.docker_args, dev)


def run_config(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.edit and args.items:
    raise ValueError("Give NAME, NAME=VALUE, or --edit, not both")
  dev = dev_ctx(ctx)
  app = dev_app_id(args.target, dev)
  typed = read_typed(app, args.items, dev)
  with dev.locked(f"dev config {app}", app):
    if is_pathlike(args.target):
      source = Path(args.target).expanduser().resolve()
      _check_owner(app, source, dev)
      _claim(app, source, dev)
    spec = dev_spec(app, dev)
    generate_missing_config(spec, dev.app_store(app))
    if not args.edit and not args.items:
      print(f"Dev config file: {dev.config.app_config_path(app)}")
    configure(spec, dev, items=args.items, typed=typed, edit=args.edit)


def run_clear(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  dev = dev_ctx(ctx)
  app = dev_app_id(args.target, dev)
  if dev.run_state(app).containers:
    raise Refused(
      f"Dev app {app} still has containers; stop it first with `kelso dev stop {app}`"
    )
  if dev_clear(app, dev):
    print(f"Cleared dev state for {app}")
  else:
    print(f"No dev state for {app}")


def _check_owner(app: AppID, source: Path, dev: KelsoCtx) -> None:
  owner = dev.loaded_origin(app)
  if owner is not None and not same_path(owner, source):
    raise Refused(
      f"Dev state for {app} belongs to {owner}, not {source}; "
      f"clear it first with `kelso dev clear {app}`"
    )


def _claim(app: AppID, source: Path, dev: KelsoCtx) -> None:
  store = dev.app_store(app)
  if store.get_meta("origin") != str(source):
    store.set_meta("origin", str(source))


def _loaded_spec(app: AppID, dev: KelsoCtx) -> AppSpec | None:
  try:
    return dev.loaded_spec(app)
  except ValueError:
    return None


def _interrupt(signum, frame) -> None:
  raise KeyboardInterrupt


def _print_traffic(app: AppID, dev: KelsoCtx) -> None:
  spec = _loaded_spec(app, dev)
  if spec is None:
    return
  mode = network_mode(spec, dev)
  last = last_run(app, dev) if mode in PROXIED_MODES else None
  if last is not None:
    decided = dev.app_store(app).list_hosts()
    config_cmd = dev.config.workflow.config_cmd
    print(summary(spec, last, decided, mode, config_cmd=config_cmd))


def _fill_missing_config(spec: AppSpec, source: Path, dev: KelsoCtx) -> None:
  request = app_config_request(spec, dev)
  if not request.missing():
    return
  response = collect(
    request,
    f"set them with `kelso dev config {source} NAME=VALUE`, then run this again",
  )
  if response != EMPTY_CONFIG_RESPONSE:
    apply_app_config(spec, response, dev)


def _receipt(
  result: LoadResult, source: Path, dev: KelsoCtx, *, foreground: bool
) -> str:
  spec, run_data = result.spec, result.run_data
  app = spec.app
  rows = [("Source:", str(source)), ("Run dir:", str(run_data.run_path))]
  mounts = [
    (f"  {name}:", str(link.source))
    for name, link in run_data.volume_links.items()
    if source.is_dir() and spec.volumes[name].kind == "app"
  ]
  rows += mounts
  if not source.is_dir():
    rows.append(("", "(markdown bundle: edits take effect on the next `dev start`)"))
  elif not mounts:
    rows.append(("", "(no app volumes: nothing is mounted from it)"))

  description = describe(spec, run_data, dev)
  for i, line in enumerate(route_lines(description.routes)):
    rows.append(("Routes:" if i == 0 else "", line))
  for i, line in enumerate(port_lines(description.ports, dev.config.link_address)):
    rows.append(("Ports:" if i == 0 else "", line))

  if run_data.network_mode in PROXIED_MODES:
    rows.append(
      (
        "Network:",
        f"{run_data.network_mode}: the domains it reaches are listed when it stops",
      )
    )

  heading = (
    f"Dev {app} (ctrl-c to stop)"
    if foreground
    else f"Dev {app} (running; `kelso dev stop {app}` to stop)"
  )
  return format_labeled(heading, rows)
