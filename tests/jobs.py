from kelso.daemon.jobs import JobRunner
from kelso.lib.activity import BY_KELSOD


def run_pending(runner):
  while not runner._queue.empty():
    runner._run(runner._queue.get_nowait())


def run_job(verb, args, *, scheduled=False):
  runner = JobRunner()
  job = runner.submit(
    verb, args, started_by=BY_KELSOD if scheduled else "test", scheduled=scheduled
  )
  run_pending(runner)
  return runner.get(job["id"])
