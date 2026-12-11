from kelso.jobs.job import Job, logger
from kelso.lib.kelso import KelsoCtx
from kelso.lib.update_check import KELSO, check_updates


class UpdateCheckJob(Job):
  name = "update-check"
  description = "Check the mirrored repos and kelso itself for a newer version"
  quiet_on_schedule = True
  own_thread = True

  def run(self, ctx: KelsoCtx) -> None:
    changed = check_updates(ctx)
    if not changed:
      logger.info("Kelso and every mirrored repo are up to date.")
    for name in changed:
      if name == KELSO:
        logger.info("A newer kelso is out: `kelso system update` installs it.")
      else:
        logger.info("Repo %s has changed: `kelso repo update %s`.", name, name)
