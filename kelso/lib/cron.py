import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from kelso.lib.apps import AppID
from kelso.lib.cronexpr import CronSchedule
from kelso.lib.kelso import KelsoCtx

logger = logging.getLogger("kelso.cron")

SCHEDULED = "scheduled"
SKIP = "skip"
DISABLED = "disabled"


@dataclass(frozen=True)
class CronRun:
  app_id: AppID
  name: str
  command: str
  args: str
  schedule: str
  # Aware, in the host's local zone.
  next_at: datetime
  runnable: bool
  enabled: bool = True

  @property
  def status(self) -> str:
    if not self.enabled:
      return DISABLED
    return SCHEDULED if self.runnable else SKIP


def cron_runs(ctx: KelsoCtx) -> list[CronRun]:
  last_ran = {
    key.removeprefix("apps/"): entry.value
    for key, entry in ctx.activity_log.scan("apps/").items()
    if "/cron/" in key
  }
  now = datetime.now(UTC)
  runs = []
  for observation in ctx.observations():
    try:
      spec = ctx.loaded_spec(observation.app_id) if observation.loaded else None
    except ValueError as e:
      logger.error("cron jobs for %s skipped: %s", observation.app_id, e)
      continue
    if spec is None or not spec.manifest.cron:
      continue
    app = observation.app_id
    up = {c.run_unit for c in observation.containers if c.state.lower() == "running"}
    store = ctx.app_store(app)
    loaded_at = store.get_meta("loaded_at")
    disabled = store.disabled_cron()
    for name, entry in spec.manifest.cron.items():
      since = last_ran.get(f"{app}/cron/{name}") or loaded_at
      runs.append(
        CronRun(
          app_id=app,
          name=name,
          command=entry.command,
          args=entry.args,
          schedule=entry.schedule,
          next_at=_next(entry.schedule, _instant(since) if since else now),
          runnable=spec.commands[entry.command].run_unit in up,
          enabled=name not in disabled,
        )
      )
  return sorted(runs, key=lambda run: (run.next_at, run.app_id, run.name))


def _instant(text: str) -> datetime:
  return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _next(schedule: str, since: datetime) -> datetime:
  local = since.astimezone().replace(tzinfo=None)
  return CronSchedule.parse(schedule).next_after(local).astimezone()
