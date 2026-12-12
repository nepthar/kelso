from kelso.jobs.job import Job, logger
from kelso.lib.kelso import KelsoCtx
from kelso.lib.metric import record_host_stats, record_volume_sizes
from kelso.lib.rollup import rollup_metrics


class VolumeMetricsJob(Job):
  name = "volume-metrics"
  description = "Record volume and kelso directory sizes"
  quiet_on_schedule = True

  def run(self, ctx: KelsoCtx) -> None:
    n = record_volume_sizes(ctx)
    logger.info("Recorded %d volume size gauges", n)


class HostMetricsJob(Job):
  name = "host-metrics"
  description = "Record host and running-app resource gauges"
  quiet_on_schedule = True

  def run(self, ctx: KelsoCtx) -> None:
    n = record_host_stats(ctx)
    logger.info("Recorded %d host gauges", n)


class MetricsRollupJob(Job):
  name = "metrics-rollup"
  description = "Roll old metrics up to hourly and daily, and drop what is past keeping"

  def run(self, ctx: KelsoCtx) -> None:
    for tier, n in rollup_metrics(ctx).items():
      logger.info("Wrote %d %s rollups", n, tier)
