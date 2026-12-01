from kelso.jobs.job import Job, logger
from kelso.lib.activity import BY_CRON
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.cron import find_cron, run_cron, tick


class CronTickJob(Job):
  name = "cron-tick"
  description = "Run the apps' cron jobs that are due"
  quiet_on_schedule = True
  own_thread = True

  def run(self, ctx: KelsoCtx) -> None:
    ran = tick(ctx, by=f"cron tick ({self.started_by})", started_by=BY_CRON)
    if ran is None:
      logger.info("Another cron tick is running; this one did nothing.")
    elif not ran:
      logger.info("No cron jobs were due.")
    for run in ran or ():
      logger.info("Ran %s of %s", run.name, run.app_id)


class CronJob(Job):
  name = "cron"
  description = "Run one of an app's cron jobs now, enabled or not"
  required_args = ("app", "job")
  own_thread = True

  def init(self, ctx: KelsoCtx, kwargs: dict[str, str]) -> None:
    app = ctx.resolve_app_id(kwargs["app"])
    self.cron = find_cron(ctx, app, kwargs["job"])
    self.app = str(app)
    self.args["app"] = self.app

  def run(self, ctx: KelsoCtx) -> None:
    run_cron(self.cron, ctx)
    logger.info("Ran cron job %s of %s", self.cron.name, self.app)
