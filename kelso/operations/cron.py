from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.operations._common import logger


def set_cron_enabled(ctx: KelsoCtx, app: AppID, name: str, enabled: bool) -> None:
  with ctx.app_lock(app, f"cron {app} {name}"):
    jobs = ctx.require_loaded_spec(app).manifest.cron
    if name not in jobs:
      have = ", ".join(jobs) or "none"
      raise ValueError(f"{app} has no cron job {name!r}; its cron jobs: {have}")
    ctx.app_store(app).set_cron_disabled(name, not enabled)
    logger.info("%s cron job %s of %s", "Enabled" if enabled else "Disabled", name, app)
