import argparse
import logging

from tabulate import tabulate

from kelso.lib.apps import AppID
from kelso.lib.groups import app_status, run_group
from kelso.lib.kelso import KelsoCtx
from kelso.lib.net import waiting_note
from kelso.lib.observations import (
  FINISHED,
  HEALTHY,
  OK,
  STOPPED,
  UNLOADED,
  AppObservation,
)
from kelso.lib.options import SERVICE_RUN_GROUPS
from kelso.lib.run_layout import load_run_data
from kelso.lib.spec import AppSpec
from kelso.lib.views import config_status

EMPTY = "-"

logger = logging.getLogger("kelso.cli")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "ps", help="List loaded Kelso apps and their state, leaving out services"
  )
  parser.add_argument(
    "-a",
    "--all",
    action="store_true",
    help=(
      "List services too (run_group always, service, network), and apps that "
      "are not loaded but whose config or data kelso kept"
    ),
  )
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("ps"):
    rows = []
    hidden: list[AppObservation] = []
    for observation in ctx.observations():
      if args.all:
        if not (observation.loaded or observation.known):
          continue
      elif not observation.loaded:
        continue
      elif run_group(observation.app_id, ctx) in SERVICE_RUN_GROUPS:
        hidden.append(observation)
        continue
      try:
        spec = (
          _bundle_spec(observation.app_id, ctx)
          if observation.state == UNLOADED
          else ctx.loaded_spec(observation.app_id)
        )
        config = _config(observation, spec, ctx)
      except ValueError as e:
        logger.warning("%s", e)
        spec, config = None, "broken manifest"
      status = _status(observation, spec)
      if spec is not None and observation.loaded:
        dev = "dev" if ctx.dev_source(observation.app_id) else None
        status = ", ".join(filter(None, (status, dev, waiting_note(spec, ctx))))
      rows.append(
        (
          observation.app_id,
          status,
          config,
          _volumes(observation, spec),
          observation.last_action or EMPTY,
          _version(observation, spec),
        )
      )
    print(
      tabulate(
        rows,
        headers=["APP_ID", "STATUS", "CONFIG", "VOLUMES", "LAST_ACTION", "VERSION"],
        tablefmt="simple",
        disable_numparse=True,
      )
    )
    if hidden:
      _hidden_services(hidden, ctx)


def _stopped_or_down(observation: AppObservation) -> str:
  # "stopped" is `kelso stop`, which `kelso up` leaves alone; anything else
  # that is not running, `up` starts.
  return STOPPED if observation.stopped else "down"


def _hidden_services(hidden: list[AppObservation], ctx: KelsoCtx) -> None:
  count = f"{len(hidden)} service{'s' if len(hidden) != 1 else ''}"
  wrong = [
    f"{o.app_id} is {_stopped_or_down(o) if status == STOPPED else status}"
    for o in hidden
    if (status := app_status(o, ctx)) not in (OK, HEALTHY)
  ]
  if wrong:
    logger.warning(
      "%s not listed, and %s. `kelso ps -a` lists them.", count, ", ".join(wrong)
    )
  else:
    logger.info("%s not listed, all running. `kelso ps -a` lists them.", count)


def _bundle_spec(app: AppID, ctx: KelsoCtx) -> AppSpec | None:
  try:
    return ctx.bundle_spec(app)
  except ValueError:
    return None


def _status(observation: AppObservation, spec: AppSpec | None) -> str:
  if not observation.loaded:
    return observation.state
  status = observation.status(*((spec.run_units, spec.one_shots) if spec else ()))
  if status == FINISHED:
    return status
  if status == STOPPED:
    return _stopped_or_down(observation)
  return "running" if status == OK else f"running ({status})"


def _config(observation: AppObservation, spec: AppSpec | None, ctx: KelsoCtx) -> str:
  if not observation.config_exists:
    return EMPTY
  if observation.state == UNLOADED:
    if spec is None:
      return "kept"
    return config_status(spec, ctx.app_store(observation.app_id))
  if spec is None:
    return EMPTY
  if load_run_data(spec, ctx).start_blockers:
    return "missing"
  # Complete; a start applies it, so only what is running can be behind.
  if observation.changes_pending and observation.running_count:
    return "restart"
  return "ready"


def _version(observation: AppObservation, spec: AppSpec | None) -> str:
  version = spec.version if spec else EMPTY
  if observation.update_version:
    return f"{version} ({observation.update_version} available)"
  if observation.newer_images:
    return f"{version} (newer image)"
  return version


def _volumes(observation: AppObservation, spec: AppSpec | None) -> str:
  if spec is None:
    return EMPTY
  count = str(len(spec.volumes))
  if observation.state != UNLOADED:
    return count
  return f"{count} kept" if observation.volumes_exist else EMPTY
