"""`kelso config`, and the line-by-line form that asks for config on a terminal."""

import json
import logging
import shlex
import sys
from getpass import getpass

from kelso.cli.base import (
  RAW,
  Refused,
  arg,
  command,
  flag,
  parse_kv,
  read_secret,
  table,
)
from kelso.cli.deploy import run_remote
from kelso.lib.apps import AppID
from kelso.lib.config import NONE_ROUTE_PROVIDER_TAG
from kelso.lib.configflow import (
  BACKUP_PREFIX,
  NETWORK_FIELD,
  ConfigField,
  ConfigRequest,
  app_config_request,
  apply_app_config,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.observations import observe
from kelso.lib.spec import AppSpec
from kelso.lib.views import config_request_view

logger = logging.getLogger("kelso.cli")

FROM_STDIN = "-"
REVIEW = "'s' to submit, a name or number to change, 'q' to cancel"


def _ask(entry: ConfigField, edits: dict[str, str]) -> None:
  current = edits.get(entry.name) or entry.display()
  shown = "(set)" if entry.secret and entry.name in edits else current
  prompt = f"{entry.name} [{shown}]: "
  if entry.desc:
    print(f"  {entry.desc}")
  if entry.choices is not None:
    some = "one or more, comma-separated, of" if entry.multi else "one of"
    alone = f" (or {entry.empty_value} for none)" if entry.empty_value else ""
    if entry.primary_desc:
      alone += "; the first is the primary"
    print(
      f"  {some}: {', '.join(entry.labels or entry.choices) or '(none defined)'}{alone}"
    )
  ask = getpass if entry.secret and sys.stdin.isatty() else input
  if value := ask(prompt).strip():
    edits[entry.name] = value


def run_form(request: ConfigRequest) -> dict[str, str]:
  edits: dict[str, str] = {}
  missing = request.missing()
  print(request.title)
  if request.note:
    print(request.note)
  print("Enter keeps the current value.")

  def value(entry: ConfigField) -> str:
    if entry.name not in edits:
      return entry.display()
    return "(set)" if entry.secret else edits[entry.name]

  try:
    for title, fields in request.groups():
      shown = [f for f in fields if f.section == "config" or f.name in missing]
      for entry in shown:
        _ask(entry, edits)
      folded = [f for f in fields if f not in shown]
      more = f"Show {title.lower()} ({len(folded)})? [y/N] "
      if folded and input(more).strip().lower() in ("y", "yes"):
        for entry in folded:
          _ask(entry, edits)
    while True:
      fields = request.fields
      rows = [[f"{i}.", f.name, value(f)] for i, f in enumerate(fields, start=1)]
      print("")
      print(table(rows, ["", "name", "value"]))
      choice = input(f"[{REVIEW}] ").strip()
      if choice in ("q", "quit"):
        return {}
      if choice in ("s", "submit", ""):
        errors = request.validate(edits)
        if not errors:
          return edits
        for err in errors:
          print(f"  - {err}")
        continue
      if choice.isdigit():
        index = int(choice)
        entry = fields[index - 1] if 1 <= index <= len(fields) else None
      else:
        entry = request.field(choice)
      if entry is None:
        print(f"No field {choice!r}. {REVIEW}")
      else:
        _ask(entry, edits)
  except EOFError:
    return {}


def collect(request: ConfigRequest, instead: str) -> dict[str, str]:
  if not sys.stdin.isatty():
    missing = ", ".join(request.missing())
    needs = f" needs {missing}, and" if missing else ":"
    raise Refused(f"{request.title}{needs} there is no terminal to ask on; {instead}")
  return run_form(request)


def _sets(a) -> bool:
  return a.edit or a.json_response or any("=" in item for item in a.items)


@command(
  "config",
  "View or set an app's config, routes, volume binds, and network mode",
  arg("app", metavar="APP", help="App ID of a loaded app, or of an app in a repo"),
  arg(
    "items",
    nargs="*",
    metavar="NAME[=VALUE]",
    help="A name to print, or NAME=VALUE to set (repeatable)",
  ),
  flag("--edit", "-e", help="Fill in this app's config interactively"),
  flag(
    "--json",
    help="Print everything this app can be asked, as a ConfigRequest in JSON",
  ),
  flag(
    "--json-response",
    help='Apply a ConfigResponse read from stdin: {"values": {NAME: VALUE}}',
  ),
  arg(
    "--host",
    metavar="HOST",
    help="Run this on HOST, a host you can `ssh` to, instead of here",
  ),
  formatter_class=RAW,
  description=(
    "With no NAME, lists everything. A NAME prints that one value;\n"
    "NAME=VALUE sets it. Besides the app's own config, the names are\n"
    "route.<route>, volume.<volume>, backup.<volume> and network.mode.\n"
    "\n"
    "A secret is never given on the command line: NAME=- asks for it on a\n"
    "terminal, or reads it from stdin. One NAME=- per call.\n"
    "\n"
    "--host HOST runs the same command on HOST over ssh.\n"
    "\n"
    "Changes to a loaded app take effect when it next starts;\n"
    "`kelso restart <app>` applies them to a running one."
  ),
  epilog=(
    "examples:\n"
    "  kelso config immich                        list everything\n"
    "  kelso config immich route.main             print one value\n"
    "  kelso config immich route.main=web,lan network.mode=watch\n"
    "  kelso config immich db_password=-          asks for it, hidden\n"
    "  kelso config immich network.mode=default   back to the manifest's\n"
    "  kelso config immich --edit --host den       the form, for den's immich"
  ),
  activity=lambda a: "config" if not a.host and _sets(a) else None,
)
def config(args, ctx: KelsoCtx) -> None:
  modes = {"--edit": args.edit, "--json": args.json}
  modes["--json-response"] = args.json_response
  if args.host:
    words = [args.app, *args.items, *(name for name, on in modes.items() if on)]
    run_remote(args.host, f"kelso config {shlex.join(words)}")
    return
  app, items = ctx.resolve_app_id(args.app), args.items
  # Asked for before the lock, which nothing else should wait on while you type.
  secrets = typed_values(items, f"kelso config {app}")
  with ctx.locked(f"config {app}", app):
    # A bundle's spec refuses an id carried by two sources, or with no manifest.
    loaded = ctx.loaded_paths(app).exists()
    spec = ctx.require_loaded_spec(app) if loaded else ctx.bundle_spec(app)
    if sum(modes.values()) + bool(items) > 1:
      raise ValueError(
        "Give one of NAME, NAME=VALUE, --edit, --json or --json-response"
      )
    request = app_config_request(spec, ctx)
    if args.json:
      print(json.dumps(config_request_view(request)))
    elif args.json_response:
      _apply(spec, json.load(sys.stdin)["values"], ctx)
    elif args.edit:
      _edit(spec, request, ctx)
    elif not items:
      _list(spec, request, ctx)
    elif any("=" in item for item in items):
      _apply(spec, set_values(spec, request, items, secrets, _refuse_unknown), ctx)
    elif len(items) == 1:
      _get(request, items[0])
    else:
      raise ValueError("Give one NAME to print, or NAME=VALUE pairs to set")


def _get(request: ConfigRequest, name: str) -> None:
  field = request.field(name)
  if field is None:
    raise ValueError(
      f"{request.title} has no config named {name!r}; "
      f"`kelso config {request.title}` lists them"
    )
  if field.secret:
    if not field.secret_set:
      raise SystemExit(1)
    print("set")
  elif field.value is not None:
    print(field.value)
  elif field.default is not None:
    logger.info("Config %s using default value", name)
    print(field.default)
  else:
    raise SystemExit(1)


def typed_values(items: list[str], cmd: str) -> dict[str, str]:
  """Each NAME=- of `items`, asked for on the terminal or read from stdin."""
  names = [item.partition("=")[0] for item in items if item.endswith(f"={FROM_STDIN}")]
  if len(names) > 1:
    raise ValueError(
      f"Only one NAME=- per call, since there is one stdin; `{cmd} --edit` sets several"
    )
  return {name: read_secret(name) for name in names}


def set_values(
  spec: AppSpec,
  request: ConfigRequest,
  items: list[str],
  typed: dict[str, str],
  unknown,
  *,
  inline_secrets: bool = False,
) -> dict[str, str]:
  pairs = [parse_kv(item, "NAME=VALUE") for item in items]
  names = [name for name, _ in pairs]
  if repeated := sorted({n for n in names if names.count(n) > 1}):
    raise ValueError(f"{', '.join(repeated)} given more than once")
  values = {}
  for name, value in pairs:
    field = request.field(name)
    if field is None:
      unknown(spec, name)
    elif field.secret and name not in typed and not inline_secrets:
      raise ValueError(
        f"{name} is a secret, and would land in your shell history; "
        f"give it as {name}=- to type it, or pipe it on stdin"
      )
    value = typed.get(name, value)
    if name == NETWORK_FIELD and value == "default":
      value = spec.network_mode
    values[name] = value
  return values


def _refuse_unknown(spec: AppSpec, name: str) -> None:
  volume_name = name.removeprefix(BACKUP_PREFIX)
  volume = spec.volumes.get(volume_name)
  if name.startswith(BACKUP_PREFIX) and volume is not None:
    always = {"data": "always backed up"}.get(volume.kind, "never backed up")
    raise ValueError(
      f"Volume {volume_name} is a {volume.kind} volume, which is {always}; "
      f"only bulk volumes can be turned on or off"
    )
  raise ValueError(
    f"{spec.app} has no config named {name!r}; `kelso config {spec.app}` lists them"
  )


def _edit(spec: AppSpec, request: ConfigRequest, ctx: KelsoCtx) -> None:
  app = spec.app
  if not request.fields:
    print(f"App {app} declares no config")
    return
  response = collect(
    request, f"set values with `kelso config {app} NAME=VALUE` (see --help)"
  )
  if not response:
    print("No changes")
  else:
    _apply(spec, response, ctx)


def report(written: list[str], request: ConfigRequest) -> None:
  print(f"Set {', '.join(written)}" if written else "No changes")
  missing = [
    f"{name} (secret)" if request.field(name).secret else name
    for name in request.missing()
  ]
  print(
    f"Still needs: {', '.join(missing)}" if missing else "All required config is set"
  )


def _apply(spec: AppSpec, response: dict[str, str], ctx: KelsoCtx) -> None:
  app: AppID = spec.app
  written = apply_app_config(spec, response, ctx)
  report(written, app_config_request(spec, ctx))
  if written and ctx.is_loaded(app) and observe(app, ctx).running_count:
    logger.info(f"Takes effect on restart: kelso restart {app}")


def section(title: str, rows: list, headers: list[str]) -> None:
  if rows:
    print(f"\n{title}:")
    print(table(rows, headers))


def list_fields(spec: AppSpec, request: ConfigRequest, store, shown) -> None:
  """The network line, each group of plain fields, and the host volume binds."""
  network = spec.network_mode
  if mode := store.get_network_mode():
    network = f"{mode} (set by you; the manifest says {network})"
  print(f"Network: {network}")
  for title, fields in request.groups():
    # Binds and route assignments have their own tables.
    rows = [[f.name, shown(f), f.desc] for f in fields if "." not in f.name]
    section(title, rows, ["name", "value", "description"])


def bind_rows(spec: AppSpec, store) -> list[list[str]]:
  binds = store.list_binds()
  return [
    [name, binds.get(name) or "(not bound)"]
    for name, volume in spec.volumes.items()
    if volume.kind == "host"
  ]


def _list(spec: AppSpec, request: ConfigRequest, ctx: KelsoCtx) -> None:
  store = ctx.app_store(spec.app)
  print(f"Configuration parameters for: {spec.app}")
  list_fields(spec, request, store, ConfigField.display)
  assigned = store.list_route_assignments()
  rows = []
  for name, route in spec.routes.items():
    tags = assigned.get(name)
    shown = "(unassigned)" if tags is None else ", ".join(tags)
    admin = "yes" if route.admin else ""
    rows.append([name, shown or NONE_ROUTE_PROVIDER_TAG, admin, route.desc or ""])
  section("Route assignments", rows, ["route", "providers", "admin", "description"])
  on = store.backed_up_bulk()
  rows = [
    [name, "on" if name in on else "off"]
    for name, volume in spec.volumes.items()
    if volume.kind == "bulk"
  ]
  section("Bulk volume backups", rows, ["volume_name", "backup"])
  section("Host volume binds", bind_rows(spec, store), ["volume_name", "host_volume"])
