from kelso.jobs.job import Job, logger
from kelso.lib.cleanup import TEMP_AND_LOGS, UNUSED, cleanup_plan
from kelso.lib.kelso import KelsoCtx
from kelso.lib.util import fmt_size
from kelso.operations.cleanup import cleanup


class CleanupJob(Job):
  name = "cleanup"
  description = (
    "Delete what no app needs any more; with temp, empty the temp and logs of "
    "stopped apps instead"
  )
  optional_args = ("temp",)

  def run(self, ctx: KelsoCtx) -> None:
    what = TEMP_AND_LOGS if self._bool_arg(self.args, "temp") else UNUSED
    with ctx.kelso_lock("cleanup"):
      plan = cleanup_plan(ctx, what)
    for item in plan.skipped:
      logger.info("Leaving the temp and logs of %s: it is running", item.app)
    if not plan.items:
      logger.info("Nothing to clean up.")
      return
    cleanup(plan, ctx)
    logger.info("Freed up to %s.", fmt_size(plan.size))
