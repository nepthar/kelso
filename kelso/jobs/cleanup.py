from kelso.jobs.job import Job, logger
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import cleanup, cleanup_plan
from kelso.lib.util import fmt_size


class CleanupJob(Job):
  name = "cleanup"
  description = "Delete what kelso no longer needs"
  optional_args = ("temp",)

  def run(self, ctx: KelsoCtx) -> None:
    with ctx.kelso_lock("cleanup"):
      plan = cleanup_plan(ctx, temp=self._bool_arg(self.args, "temp"))
    for app in plan.skipped:
      logger.info("Leaving the temp and logs of %s: it is running", app)
    if not plan.items:
      logger.info("Nothing to clean up.")
      return
    cleanup(plan, ctx)
    logger.info("Freed up to %s.", fmt_size(plan.size))
