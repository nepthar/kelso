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
      facts = app_facts(observation, ctx) if observation.loaded else None
      spec = facts.spec if facts else _bundle_spec(observation.app_id, ctx)
      config = EMPTY
      if facts:
        if facts.manifest_error:
          logger.warning("%s", facts.manifest_error)
        config = facts.configured or EMPTY
        if config == "ready" and facts.needs_restart:
          config = "restart"
      elif observation.config_exists:
        config = (
          config_status(spec, ctx.app_store(observation.app_id)) if spec else "kept"
        )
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
