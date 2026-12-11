from kelso.jobs.job import Job
from kelso.lib.groups import check_level
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown


class UpJob(Job):
  name = "up"
  description = "Start apps up to a level, in run_group order; stops nothing"
  optional_args = ("level", "timeout")

  def init(self, ctx: KelsoCtx, kwargs: dict[str, str]) -> None:
    self.level = kwargs.get("level", "") or "apps"
    check_level(self.level)
    raw = kwargs.get("timeout", "")
    try:
      self.wait = float(raw) if raw else updown.DEFAULT_WAIT
    except ValueError:
      raise ValueError(f"timeout {raw!r} is not a number of seconds") from None

  def run(self, ctx: KelsoCtx) -> None:
    problems = updown.up(ctx, self.level, wait=self.wait)
    if problems:
      raise RuntimeError("; ".join(problems))


class DownJob(Job):
  name = "down"
  description = "Stop apps down to a level, in reverse run_group order; starts nothing"
  optional_args = ("level",)

  def init(self, ctx: KelsoCtx, kwargs: dict[str, str]) -> None:
    self.level = kwargs.get("level", "") or "services"
    check_level(self.level)

  def run(self, ctx: KelsoCtx) -> None:
    problems = updown.down(ctx, self.level)
    if problems:
      raise RuntimeError("; ".join(problems))
