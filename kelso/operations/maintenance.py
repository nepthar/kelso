import logging

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx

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
