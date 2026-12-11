import argparse
import logging

from tabulate import tabulate

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lists import AppFacts, app_facts
from kelso.lib.net import waiting_note
from kelso.lib.observations import HEALTHY, OK, UNLOADED, AppObservation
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
    hidden: list[AppFacts] = []
    for observation in ctx.observations():
      if not (observation.loaded or (args.all and observation.known)):
        continue
      try:
        spec = (
          _bundle_spec(observation.app_id, ctx)
          if observation.state == UNLOADED
          else ctx.loaded_spec(observation.app_id)
        )
        broken = False
      except ValueError as e:
        logger.warning("%s", e)
        spec, broken = None, True
      facts = app_facts(observation, ctx, spec) if observation.loaded else None
      if facts is not None and facts.service and not args.all:
        hidden.append(facts)
        continue
      config = "broken manifest" if broken else _config(spec, facts, observation, ctx)
      status = _status(facts) if facts else observation.state
      if spec is not None and facts is not None:
        dev = "dev" if facts.dev else None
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
      _hidden_services(hidden)


def _hidden_services(hidden: list[AppFacts]) -> None:
  count = f"{len(hidden)} service{'s' if len(hidden) != 1 else ''}"
  wrong = [
    f"{facts.observation.app_id} is {facts.shown_status}"
    for facts in hidden
    if facts.status not in (OK, HEALTHY)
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


def _status(facts: AppFacts) -> str:
  if facts.running:
    return "running" if facts.status == OK else f"running ({facts.status})"
  return facts.shown_status


def _config(
  spec: AppSpec | None,
  facts: AppFacts | None,
  observation: AppObservation,
  ctx: KelsoCtx,
) -> str:
  if not observation.config_exists:
    return EMPTY
  if facts is None:
    if spec is None:
      return "kept"
    return config_status(spec, ctx.app_store(observation.app_id))
  if spec is None:
    return EMPTY
  if facts.needs_config:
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
