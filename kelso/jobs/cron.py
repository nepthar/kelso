from kelso.cron import tick
from kelso.jobs.job import Job, logger
from kelso.lib.activity import BY_CRON, BY_KELSOD
from kelso.lib.kelso import KelsoCtx


class CronTickJob(Job):
  name = "cron-tick"
  description = "Run the apps' cron jobs that are due"
  quiet_on_schedule = True
  own_thread = True

  def run(self, ctx: KelsoCtx) -> None:
    ran = tick(
      ctx,
      by=f"cron tick ({self.started_by})",
      started_by=BY_CRON if self.started_by == BY_KELSOD else self.started_by,
    )
    if ran is None:
      logger.info("Another cron tick is running; this one did nothing.")
    elif not ran:
      logger.info("No cron jobs were due.")
    for run in ran or ():
      logger.info("Ran %s of %s", run.name, run.app_id)
