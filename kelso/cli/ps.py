import argparse
import logging

from tabulate import tabulate

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lists import AppFacts, app_facts
from kelso.lib.net import waiting_note
from kelso.lib.observations import OK, UNLOADED, AppObservation
from kelso.lib.spec import AppSpec
from kelso.lib.views import config_status

EMPTY = "-"

logger = logging.getLogger("kelso.cli")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "ps", help="Show the state of loaded apps and services"
  )
  parser.add_argument(
    "-a",
    "--all",
    action="store_true",
    help="Also list unloaded apps with saved configuration or data",
  )
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("ps"):
    rows = []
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
      config = "broken manifest" if broken else _config(spec, facts, observation, ctx)
      status = status_word(facts) if facts else observation.state
      kind = EMPTY
      if spec is not None and facts is not None:
        kind = "service" if facts.service else "app"
        dev = "dev" if facts.dev else None
        status = ", ".join(filter(None, (status, dev, waiting_note(facts, ctx))))
      rows.append(
        (
          observation.app_id,
          status,
          config,
          _volumes(observation, spec),
          observation.last_action or EMPTY,
          kind,
          _version(observation, spec),
        )
      )
    print(
      tabulate(
        rows,
        headers=[
          "APP_ID",
          "STATUS",
          "CONFIG",
          "VOLUMES",
          "LAST_ACTION",
          "KIND",
          "VERSION",
        ],
        tablefmt="simple",
        disable_numparse=True,
      )
    )


def _bundle_spec(app: AppID, ctx: KelsoCtx) -> AppSpec | None:
  try:
    return ctx.bundle_spec(app)
  except ValueError:
    return None


def status_word(facts: AppFacts) -> str:
  if facts.running:
    return "running" if facts.status == OK else f"running ({facts.status})"
  return facts.status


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
  if facts.needs_restart:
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
