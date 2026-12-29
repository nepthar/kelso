import logging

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
