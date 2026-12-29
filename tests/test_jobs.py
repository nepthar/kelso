import pytest

from kelso.cli.system import MAINTENANCE
from kelso.daemon.jobs import JobRunner
from kelso.daemon.verbs import VERBS
from kelso.lib.config import load_config_file
from kelso.lib.kelso import KelsoCtx
from kelso.operations.maintenance import BUILTINS


def test_queued_arguments_are_snapshots_and_host_state_is_read_later(kelso_env):
  contexts = []

  def fresh():
    ctx = KelsoCtx(load_config_file(kelso_env.config))
    contexts.append(ctx)
    return ctx

  jobs = JobRunner(fresh)
  args = {"app": "ports-demo"}
  queued = jobs.submit("stop", args, started_by="test")
  assert queued["state"] == "queued" and not contexts
  args["app"] = queued["args"]["app"] = "other"
  assert kelso_env.run("start", "ports-demo").returncode == 0
  assert jobs.run_pending() == 1
  done = jobs.get(queued["id"])
  assert done["state"] == "done", done["error"]
  assert done["args"] == {"app": "ports-demo"}
  assert len(contexts) == 1


def test_a_context_failure_does_not_strand_the_queue(kelso_env):
  attempts = iter([None, KelsoCtx(load_config_file(kelso_env.config))])

  def fresh():
    ctx = next(attempts)
    if ctx is None:
      raise ValueError("config missing")
    return ctx

  jobs = JobRunner(fresh)
  for _ in range(2):
    jobs.submit("load", {"app": "ports-demo"}, started_by="test")
  assert jobs.run_pending() == 2
  second, first = jobs.list()
  assert first["state"] == "failed" and first["error"] == "config missing"
  assert first["finished_at"] and first["log"] is None
  assert second["state"] == "done"


@pytest.mark.parametrize("verb", ["cron-tick", "image-check"])
def test_independent_jobs_cannot_overlap(verb):
  jobs = JobRunner(lambda: pytest.fail("submission needs no context"))
  first = jobs.submit(verb, {}, started_by="test")
  with pytest.raises(ValueError, match="already running"):
    jobs.submit(verb, {}, started_by="test")
  jobs.submit(verb, {}, started_by="kelsod", scheduled=True)
  assert jobs.list() == [first]
  assert VERBS[verb].own_thread


def test_all_builtin_schedules_name_described_verbs():
  assert set(MAINTENANCE) == set(BUILTINS) - {"cron-tick"}
  for name in BUILTINS:
    assert VERBS[name].description
