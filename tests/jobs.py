from kelso.daemon.jobs import JobRunner
from kelso.lib.activity import BY_KELSOD


def run_job(ctx, verb, args, *, scheduled=False):
  runner = JobRunner(lambda: ctx)
  job = runner.submit(
    verb, args, started_by=BY_KELSOD if scheduled else "test", scheduled=scheduled
  )
  assert runner.run_pending() == 1
  return runner.get(job["id"])
