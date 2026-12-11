from kelso.jobs.job import Job
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown
from kelso.lib.options import APPS, SERVICES


class UpJob(Job):
  name = "up"
  description = "Start everything, or only the services; stops nothing"
  optional_args = ("which", "timeout")

  def init(self, ctx: KelsoCtx, kwargs: dict[str, str]) -> None:
    self.which = kwargs.get("which", "") or APPS
    updown.check_which(self.which)
    raw = kwargs.get("timeout", "")
    try:
      self.wait = float(raw) if raw else updown.DEFAULT_WAIT
    except ValueError:
      raise ValueError(f"timeout {raw!r} is not a number of seconds") from None

  def run(self, ctx: KelsoCtx) -> None:
    problems = updown.up(ctx, self.which, wait=self.wait)
    if problems:
      raise RuntimeError("; ".join(problems))


class DownJob(Job):
  name = "down"
  description = "Stop everything, or only the apps; starts nothing"
  optional_args = ("which",)

  def init(self, ctx: KelsoCtx, kwargs: dict[str, str]) -> None:
    self.which = kwargs.get("which", "") or SERVICES
    updown.check_which(self.which)

  def run(self, ctx: KelsoCtx) -> None:
    problems = updown.down(ctx, self.which)
    if problems:
      raise RuntimeError("; ".join(problems))
