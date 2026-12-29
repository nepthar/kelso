import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from kelso.daemon.verbs import VERBS
from kelso.lib.backup import next_backup_at
from kelso.lib.cronexpr import CronSchedule, describe
from kelso.lib.kelso import KelsoCtx
from kelso.operations.maintenance import EVERY, builtin_schedules

logger = logging.getLogger("kelso.scheduler")


class Scheduler:
  def __init__(
    self,
    ctx_factory: Callable[[], KelsoCtx],
    submit: Callable[[str], None],
    startup_jobs: bool,
  ):
    self._ctx_factory = ctx_factory
    self._submit = submit
    self._started = datetime.now()
    # When kelsod last submitted each of EVERY; none yet means due at once.
    self._ran: dict[str, datetime] = (
      {} if startup_jobs else dict.fromkeys(EVERY, self._started)
    )

  def run(self) -> None:
    while True:
      try:
        self.submit_due(self._ctx_factory())
      except Exception:  # noqa: BLE001 - a bad check must not kill the scheduler
        logger.exception("could not check kelso's schedule")
      time.sleep(60 - datetime.now().second)

  def _due(self, ctx: KelsoCtx, now: datetime) -> dict[str, datetime]:
    due = {
      verb: CronSchedule.parse(text).next_after(self._ran[verb])
      if verb in self._ran
      else now
      for verb, text in EVERY.items()
    }
    backup = next_backup_at(ctx, since=self._started)
    if backup is not None:
      due["scheduled-backup"] = backup
    return due

  def submit_due(self, ctx: KelsoCtx) -> None:
    disabled = ctx.kelso_db.disabled_builtins()
    now = datetime.now()
    for verb, at in self._due(ctx, now).items():
      if at > now or verb in disabled:
        continue
      self._ran[verb] = now
      try:
        self._submit(verb)
      except Exception:  # noqa: BLE001 - a missed run must not kill the scheduler
        logger.exception("could not submit scheduled %s", verb)

  def builtins(
    self, ctx: KelsoCtx, last: dict[str, dict[str, Any]]
  ) -> list[dict[str, Any]]:
    disabled = ctx.kelso_db.disabled_builtins()
    due = self._due(ctx, datetime.now())
    rows = []
    for verb, schedule in builtin_schedules(ctx).items():
      enabled = verb not in disabled
      rows.append(
        {
          "verb": verb,
          "description": VERBS[verb].description,
          "schedule": schedule,
          "every": describe(schedule) if schedule else None,
          "enabled": enabled,
          "can_disable": verb in EVERY,
          "next_at": _utc(due[verb]) if schedule and enabled else None,
          "last": last.get(verb),
        }
      )
    return rows


def _utc(local: datetime | None) -> str | None:
  if local is None:
    return None
  return local.astimezone(UTC).isoformat(timespec="seconds")
