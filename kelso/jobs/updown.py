from kelso.jobs.job import Job
from kelso.lib.apps import AppID
from kelso.lib.groups import members
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle import updown
from kelso.lib.options import RUN_GROUPS, validate_option


def _apps(ctx: KelsoCtx, kwargs: dict[str, str]) -> list[AppID] | None:
  group = kwargs.get("group", "")
  return members(ctx, group) if group else None


class UpJob(Job):
  name = "up"
  description = "Start apps in run_group order; stops nothing"
  optional_args = ("group", "timeout", "resume", "through")

  def init(self, ctx: KelsoCtx, kwargs: dict[str, str]) -> None:
    self.group = kwargs.get("group", "")
    _apps(ctx, kwargs)
    self.through = kwargs.get("through", "") or RUN_GROUPS[-1]
    validate_option("run_group", self.through)
    raw = kwargs.get("timeout", "")
    try:
      self.wait = float(raw) if raw else updown.DEFAULT_WAIT
    except ValueError:
      raise ValueError(f"timeout {raw!r} is not a number of seconds") from None
    self.resume = self._bool_arg(kwargs, "resume")

  def run(self, ctx: KelsoCtx) -> None:
    problems = updown.up(
      ctx,
      _apps(ctx, self.args),
      wait=self.wait,
      resume=self.resume,
      through=self.through,
    )
    if problems:
      raise RuntimeError("; ".join(problems))


class DownJob(Job):
  name = "down"
  description = "Stop apps in reverse run_group order; starts nothing"
  optional_args = ("group",)

  def init(self, ctx: KelsoCtx, kwargs: dict[str, str]) -> None:
    _apps(ctx, kwargs)

  def run(self, ctx: KelsoCtx) -> None:
    problems = updown.down(ctx, _apps(ctx, self.args))
    if problems:
      raise RuntimeError("; ".join(problems))
