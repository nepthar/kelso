import logging

from kelso.lib.apps import AppID
from kelso.lib.backup import SCHEDULED
from kelso.lib.image_check import check_images
from kelso.lib.kelso import KelsoCtx
from kelso.lib.metric import record_host_stats, record_volume_sizes
from kelso.lib.rollup import rollup_metrics
from kelso.operations.backup import report_backup, run_backups

logger = logging.getLogger("kelso.maintenance")
# Kelso's own upkeep: verb -> its cron schedule. `scheduled-backup` is one
# too, on the [backup] schedule in config.toml, which is its only switch.
EVERY = {
  "host-metrics": "*/5 * * * *",
  "cron-tick": "*/5 * * * *",
  "volume-metrics": "0 * * * *",
  "metrics-rollup": "20 0 * * *",
  "image-check": "0 4 * * *",
}
BUILTINS = (*EVERY, "scheduled-backup")


def builtin_schedules(ctx: KelsoCtx) -> dict[str, str | None]:
  return {**EVERY, "scheduled-backup": ctx.config.backup_schedule}


def set_builtin_enabled(ctx: KelsoCtx, verb: str, enabled: bool) -> None:
  with ctx.kelso_lock(f"cron {verb}"):
    if verb == "scheduled-backup":
      raise ValueError(
        "Scheduled backups follow `schedule` under [backup] in config.toml; "
        "set or remove it there to turn them on or off"
      )
    if verb not in EVERY:
      raise ValueError(
        f"{verb!r} is not one of kelso's scheduled jobs: {', '.join(EVERY)}"
      )
    ctx.kelso_db.set_builtin_disabled(verb, not enabled)
    logger.info("%s %s", "Enabled" if enabled else "Disabled", verb)


def set_cron_enabled(ctx: KelsoCtx, app: AppID, name: str, enabled: bool) -> None:
  with ctx.app_lock(app, f"cron {app} {name}"):
    jobs = ctx.require_loaded_spec(app).manifest.cron
    if name not in jobs:
      have = ", ".join(jobs) or "none"
      raise ValueError(f"{app} has no cron job {name!r}; its cron jobs: {have}")
    ctx.app_store(app).set_cron_disabled(name, not enabled)
    logger.info("%s cron job %s of %s", "Enabled" if enabled else "Disabled", name, app)


def volume_metrics(ctx: KelsoCtx) -> None:
  n = record_volume_sizes(ctx)
  logger.info("Recorded %d volume size gauges", n)


def host_metrics(ctx: KelsoCtx) -> None:
  n = record_host_stats(ctx)
  logger.info("Recorded %d host gauges", n)


def rollup(ctx: KelsoCtx) -> None:
  for tier, n in rollup_metrics(ctx).items():
    logger.info("Wrote %d %s rollups", n, tier)


def image_check(ctx: KelsoCtx) -> None:
  found = check_images(ctx)
  if not found:
    logger.info("No app has an image with a newer build.")
  for app, images in found.items():
    logger.info("%s has a newer build of %s", app, ", ".join(images))


def scheduled_backup(ctx: KelsoCtx) -> None:
  report_backup(run_backups(ctx, reason=SCHEDULED))


COMMANDS = {
  "host-metrics": host_metrics,
  "volume-metrics": volume_metrics,
  "metrics-rollup": rollup,
  "image-check": image_check,
  "scheduled-backup": scheduled_backup,
}
