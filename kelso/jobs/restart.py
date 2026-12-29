from kelso.jobs.job import Job, logger
from kelso.lib.kelso import KelsoCtx
from kelso.lib.receipt import published_urls
from kelso.operations.run import restart


class RestartJob(Job):
  name = "restart"
  description = "Stop an app and start it again, applying any config changes"
  required_args = ("app",)

  def init(self, ctx: KelsoCtx, kwargs: dict[str, str]) -> None:
    app = ctx.resolve_app_id(kwargs["app"], prefer_loaded=True)
    self.app = str(app)
    self.app_id = app

  def run(self, ctx: KelsoCtx) -> None:
    app = self.app_id
    result = restart(app, ctx)
    lines = [f"Restarted {app}"]
    lines += [f"  {url}" for url in published_urls(result.spec, result.run_data, ctx)]
    logger.info("\n".join(lines))
