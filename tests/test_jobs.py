import io

import pytest

from kelso.jobs import DONE, JOBS, Verb, logger
from kelso.lib import activity
from kelso.lib.config import load_config
from kelso.lib.kelso import KelsoCtx


def _sleep(ctx, seconds, say_name="stranger"):
  try:
    seconds = int(seconds)
  except ValueError:
    raise ValueError(f"sleep seconds must be an integer, not {seconds!r}") from None
  yield
  logger.info("Hello, %s! Sleeping for %s seconds...", say_name, seconds)
  return f"Done sleeping for {seconds} seconds!"


SleepJob = Verb("sleep", "Sleep for a given number of seconds", _sleep)


@pytest.fixture
def ctx(kelso_env) -> KelsoCtx:
  cfg = load_config()
  assert cfg is not None
  return KelsoCtx(cfg)


def _log_text(ctx, job) -> str:
  assert job.log
  return (ctx.config.activity_root / job.log).read_text()


def test_call_files_an_activity_log(ctx):
  job = SleepJob.call({"seconds": "0", "say_name": "kelso"}, ctx, started_by="test")

  assert job.state == DONE
  assert job.error is None
  assert job.id

  runs = activity.list_runs(ctx)
  assert len(runs) == 1
  assert runs[0]["verb"] == "sleep"
  assert runs[0]["app_id"] is None
  assert runs[0]["status"] == "ok"
  assert runs[0]["log"].endswith(".sleep.log")
  assert "/" not in runs[0]["log"]
  assert job.log == runs[0]["log"]

  body = _log_text(ctx, job)
  assert "# kelso sleep" in body
  assert "Hello, kelso! Sleeping for 0 seconds..." in body
  assert "Done sleeping for 0 seconds!" in body
  assert "— ok" in body


def test_echo_copies_the_log_to_the_stream(ctx):
  echo = io.StringIO()
  job = SleepJob.call(
    {"seconds": "0", "say_name": "kelso"}, ctx, echo=echo, started_by="test"
  )

  assert job.state == DONE
  # Same bytes, both places: the terminal sees what the log file keeps.
  assert "Hello, kelso!" in echo.getvalue()
  assert echo.getvalue() in _log_text(ctx, job)


def test_init_failure_does_not_file_a_log(ctx):
  with pytest.raises(ValueError, match="seconds"):
    SleepJob.call({"seconds": "nope"}, ctx, started_by="test")
  assert activity.list_runs(ctx) == []


def test_unknown_argument_is_refused_before_run(ctx):
  with pytest.raises(ValueError, match="takes no argument 'bogus'"):
    SleepJob.call({"seconds": "0", "bogus": "1"}, ctx, started_by="test")
  assert activity.list_runs(ctx) == []


def test_missing_seconds_is_refused(ctx):
  with pytest.raises(ValueError, match="requires argument 'seconds'"):
    SleepJob.call({}, ctx, started_by="test")


def test_a_failed_job_files_an_error_log(ctx):
  def fail(ctx):
    raise RuntimeError("it broke")

  with pytest.raises(RuntimeError, match="it broke"):
    Verb("fail", "", fail).call({}, ctx, started_by="test")

  runs = activity.list_runs(ctx)
  assert len(runs) == 1
  assert runs[0]["status"] == "error"
  body = (ctx.config.activity_root / runs[0]["log"]).read_text()
  assert "— error" in body
  assert "it broke" in body


def test_who_started_a_job_is_not_an_argument(ctx):
  with pytest.raises(ValueError, match="takes no argument 'started_by'"):
    JOBS["cron-tick"].prepare({"started_by": "me"}, ctx, started_by="test")


def test_as_dict_carries_no_output(ctx):
  job = SleepJob.call({"seconds": "0"}, ctx, started_by="test")
  payload = job.as_dict()
  assert payload["verb"] == "sleep"
  assert payload["state"] == DONE
  assert payload["args"] == {"seconds": "0"}
  assert payload["id"] == job.id
  assert payload["log"] == job.log
  assert payload["error"] is None
  assert payload["started_at"] and payload["finished_at"]
  assert "output" not in payload
