from unittest.mock import Mock

import pytest

from kelso.daemon import load_context
from kelso.daemon.jobs import JobRunner
from kelso.daemon.verbs import VERBS
from kelso.operations.maintenance import BUILTINS, COMMANDS
from tests.jobs import run_pending


def test_queued_arguments_are_snapshots_and_host_state_is_read_later(
  kelso_env, monkeypatch
):
  fresh = Mock(wraps=load_context)
  monkeypatch.setattr("kelso.daemon.jobs.load_context", fresh)
  jobs = JobRunner()
  args = {"app": "ports-demo"}
  queued = jobs.submit("stop", args, started_by="test")
  assert queued["state"] == "queued"
  fresh.assert_not_called()
  args["app"] = queued["args"]["app"] = "other"
  assert kelso_env.run("start", "ports-demo").returncode == 0
  run_pending(jobs)
  done = jobs.get(queued["id"])
  assert done["state"] == "done", done["error"]
  assert done["args"] == {"app": "ports-demo"}
  fresh.assert_called_once_with()


def test_a_context_failure_does_not_strand_the_queue(kelso_env, monkeypatch):
  fresh = Mock(side_effect=[ValueError("config missing"), load_context()])
  monkeypatch.setattr("kelso.daemon.jobs.load_context", fresh)
  jobs = JobRunner()
  for _ in range(2):
    jobs.submit("load", {"app": "ports-demo"}, started_by="test")
  run_pending(jobs)
  second, first = jobs.list()
  assert first["state"] == "failed" and first["error"] == "config missing"
  assert first["finished_at"] and first["log"] is None
  assert second["state"] == "done"


@pytest.mark.parametrize("verb", ["cron-tick", "image-check"])
def test_independent_jobs_cannot_overlap(verb):
  jobs = JobRunner()
  first = jobs.submit(verb, {}, started_by="test")
  with pytest.raises(ValueError, match="already running"):
    jobs.submit(verb, {}, started_by="test")
  jobs.submit(verb, {}, started_by="kelsod", scheduled=True)
  assert jobs.list() == [first]
  assert VERBS[verb].own_thread


def test_all_builtin_schedules_name_described_verbs():
  assert set(COMMANDS) == set(BUILTINS) - {"cron-tick"}
  for name in BUILTINS:
    assert VERBS[name].description
