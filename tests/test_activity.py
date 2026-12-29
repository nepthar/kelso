import io
import logging
import re
import time
from contextvars import Context
from datetime import UTC, datetime, timedelta

import pytest

import kelso.lib.docker
from kelso.action import Action
from kelso.lib import activity
from kelso.lib.apps import AppID
from kelso.lib.config import load_config
from kelso.lib.kelso import KelsoCtx
from tests.conftest import record_run


@pytest.fixture
def ctx(kelso_env):
  cfg = load_config()
  assert cfg is not None
  return KelsoCtx(cfg)


def _record(ctx, verb="start", app="demo.app", status=activity.OK, output="hello"):
  started = datetime(2026, 8, 25, 3, 30, 0, tzinfo=UTC)
  return record_run(
    ctx,
    verb,
    {"app": app or ""},
    app_id=AppID(app) if app else None,
    status=status,
    started=started,
    finished=started + timedelta(seconds=2, milliseconds=500),
    output=output,
    started_by="test",
  )


def test_a_run_leaves_a_file_and_an_index_row(ctx):
  relpath = _record(ctx, output="line one\nline two")

  path = ctx.config.activity_root / relpath
  assert relpath == "2026-08-25T033000Z.demo.app.start.log"
  assert path == ctx.config.kelso_root / "var" / "logs" / relpath
  assert path.is_file()
  body = path.read_text()
  assert "line one\nline two" in body
  assert "# kelso start demo.app" in body
  assert "— ok" in body

  runs = activity.list_runs(ctx)
  assert len(runs) == 1
  assert runs[0]["app_id"] == "demo.app"
  assert runs[0]["verb"] == "start"
  assert runs[0]["status"] == "ok"
  assert runs[0]["duration_ms"] == 2500
  assert runs[0]["available"] is True
  assert runs[0]["log"] == relpath


def test_runs_list_newest_first_and_filter_by_app(ctx):
  _record(ctx, app="one")
  _record(ctx, app="two")
  _record(ctx, app="one")

  everything = activity.list_runs(ctx)
  assert [r["app_id"] for r in everything] == ["one", "two", "one"]

  just_one = activity.list_runs(ctx, app="one")
  assert len(just_one) == 2
  assert all(r["app_id"] == "one" for r in just_one)


def test_appless_runs_omit_the_app_id(ctx):
  relpath = _record(ctx, verb="fetch", app=None, output="Loaded x")
  assert relpath == "2026-08-25T033000Z.fetch.log"

  runs = activity.list_runs(ctx, app=activity.KELSO_DIR)
  assert len(runs) == 1
  assert runs[0]["app_id"] is None
  assert runs[0]["verb"] == "fetch"


def test_reading_refuses_traversal_and_unknown_files(ctx):
  _record(ctx)
  with pytest.raises(ValueError):
    activity.read_run_log(ctx, "../../../etc/passwd")
  with pytest.raises(ValueError):
    activity.read_run_log(ctx, "nope.log")
  with pytest.raises(ValueError):
    activity.read_run_log(ctx, "..")


def test_pruning_keeps_the_newest_files_but_the_index_remembers(ctx, monkeypatch):
  monkeypatch.setattr(activity, "KEEP_RUNS", 3)
  started = datetime(2026, 8, 25, 3, 0, 0, tzinfo=UTC)
  for i in range(5):
    record_run(
      ctx,
      "start",
      {"app": "demo.app"},
      app_id=AppID("demo.app"),
      status=activity.OK,
      started=started + timedelta(minutes=i),
      finished=started + timedelta(minutes=i, seconds=1),
      output=f"run {i}",
      started_by="test",
    )

  files = sorted(ctx.config.activity_root.glob("*.log"))
  assert len(files) == 3

  runs = activity.list_runs(ctx, limit=10)
  assert len(runs) == 5
  assert [r["available"] for r in runs] == [True, True, True, False, False]


def test_two_runs_in_one_second_do_not_collide(ctx):
  a = _record(ctx, output="first")
  b = _record(ctx, output="second")
  assert a == "2026-08-25T033000Z.demo.app.start.log"
  assert b == "2026-08-25T033000Z.demo.app.start-2.log"
  assert (ctx.config.activity_root / a).read_text() != (
    ctx.config.activity_root / b
  ).read_text()


def test_begin_run_is_readable_before_finish(ctx):
  started = datetime(2026, 8, 25, 3, 30, tzinfo=UTC)
  relpath = activity.begin_run(
    ctx,
    "cmd",
    {"app": "demo.app", "command": "ping"},
    app_id=AppID("demo.app"),
    started=started,
  )
  path = ctx.config.activity_root / relpath
  assert "# kelso cmd demo.app" in path.read_text()
  assert activity.list_runs(ctx) == []

  with path.open("a") as log:
    log.write("pong\n")
  assert "pong" in activity.read_run_log(ctx, path.name)

  finished = started + timedelta(seconds=1)
  activity.finish_run(
    ctx,
    relpath,
    "cmd",
    app_id=AppID("demo.app"),
    status=activity.OK,
    started=started,
    finished=finished,
    started_by="test",
  )
  body = path.read_text()
  assert "— ok" in body
  assert "pong" in body
  runs = activity.list_runs(ctx)
  assert len(runs) == 1
  assert runs[0]["log"] == relpath
  assert runs[0]["status"] == "ok"


def test_activity_records_a_free_form_block(ctx):
  with Action(ctx, "refresh", started_by="test", app="demo.app") as act:
    logging.getLogger("kelso.lifecycle").info("stopped")
    act.write("copied 3 volumes\n")
    logging.getLogger("kelso.lifecycle").info("started")

  assert act.error is None
  body = (ctx.config.activity_root / act.log).read_text()
  assert "# kelso refresh demo.app" in body
  assert re.search(r"\d\d:\d\d:\d\dZ \w+ +stopped", body)
  assert "copied 3 volumes" in body
  assert re.search(r"\d\d:\d\d:\d\dZ \w+ +started", body)
  assert "— ok" in body

  runs = activity.list_runs(ctx)
  assert len(runs) == 1
  assert runs[0]["verb"] == "refresh"
  assert runs[0]["app_id"] == "demo.app"
  assert runs[0]["status"] == "ok"
  assert runs[0]["log"] == act.log


def test_activity_records_a_failure_and_reraises(ctx):
  act = Action(ctx, "refresh", started_by="test", app="demo.app")
  with pytest.raises(ValueError, match="volume is gone"), act:
    logging.getLogger("kelso.lifecycle").info("stopping")
    raise ValueError("volume is gone")

  assert act.error == "volume is gone"
  body = (ctx.config.activity_root / act.log).read_text()
  assert "stopping" in body
  assert "Error: volume is gone" in body
  assert "— error" in body
  assert activity.list_runs(ctx)[0]["status"] == "error"


def test_activity_echo_copies_the_log_to_a_stream(ctx):
  echo = io.StringIO()
  with Action(ctx, "refresh", started_by="test", echo=echo) as act:
    logging.getLogger("kelso").info("working")

  assert "working" in echo.getvalue()
  assert echo.getvalue() in (ctx.config.activity_root / act.log).read_text()
  assert act.log.endswith(".refresh.log")


def test_activity_subprocess_streams_into_the_log(ctx):
  with Action(ctx, "probe", started_by="test") as act:
    act.subprocess(["echo", "from the child"])
    data = act.subprocess(["echo", '{"a": 1}'], parse_json=True)
  assert data == {"a": 1}

  body = (ctx.config.activity_root / act.log).read_text()
  assert "from the child" in body
  assert '{"a": 1}' not in body


def test_activity_outside_its_block_is_refused(ctx):
  act = Action(ctx, "probe", started_by="test")
  with pytest.raises(RuntimeError, match="not running"):
    act.write("nope")
  with pytest.raises(RuntimeError, match="not running"):
    act.subprocess(["true"])
  assert activity.list_runs(ctx) == []


def test_activities_do_not_nest(ctx):
  with Action(ctx, "outer", started_by="test"):
    with pytest.raises(RuntimeError, match="inside outer's"):
      with Action(ctx, "inner", started_by="test"):
        pass
  with Action(ctx, "after", started_by="test"):
    pass
  assert [run["verb"] for run in activity.list_runs(ctx)] == ["after", "outer"]


def test_a_command_exiting_zero_is_a_success(ctx):
  with pytest.raises(SystemExit):
    with Action(ctx, "cmd", started_by="test"):
      raise SystemExit(0)
  with pytest.raises(SystemExit):
    with Action(ctx, "cmd", started_by="test"):
      raise SystemExit(3)
  failed, ok = activity.list_runs(ctx)
  assert ok["status"] == "ok"
  assert failed["status"] == "error"
  assert "exited with status 3" in activity.read_run_log(ctx, failed["log"])


def test_a_subprocess_streams_each_line_as_it_comes(ctx):
  seen = []

  class Clock(io.StringIO):
    def write(self, text):
      seen.append((time.monotonic(), text))
      return len(text)

  start = time.monotonic()
  with Action(ctx, "slow", echo=Clock(), started_by="test") as act:
    act.subprocess(["sh", "-c", "echo first; sleep 0.2; echo second"])
  first = next(when for when, text in seen if "first" in text)
  assert first - start < 0.15


def test_docker_left_uncaptured_can_be_captured_for_a_block(ctx):
  echo = io.StringIO()
  with Action(ctx, "start", echo=echo, capture_docker=False, started_by="test") as act:
    assert kelso.lib.docker._output_sink.get() is None
    with activity.capture_docker_output():
      kelso.lib.docker._output_sink.get().write("\x1b[Kcompiled\x1b[0m\n")
    assert kelso.lib.docker._output_sink.get() is None
  assert echo.getvalue() == "\x1b[Kcompiled\x1b[0m\n"
  assert "\ncompiled\n" in (ctx.config.activity_root / act.log).read_text()
  with Action(ctx, "start", started_by="test"):
    assert kelso.lib.docker._output_sink.get() is not None


def test_a_run_with_no_trailer_is_running_only_while_its_process_lives():
  now = datetime.now(UTC).isoformat(timespec="seconds")
  mine = f"# kelso start\n# started {now}\n# pid {activity.os.getpid()}\n\nhello\n"
  assert activity.run_state(mine) == activity.RUNNING
  assert activity.run_state(mine + "# — ok · finished x · 0.1s\n") == activity.OK
  # Past any pid a kernel hands out; and nothing started in 2000 outlived a boot.
  assert activity.run_state(
    mine.replace(f"pid {activity.os.getpid()}", "pid 999999999")
  ) == (activity.KILLED)
  assert activity.run_state(mine.replace(now, "2000-01-01T00:00:00+00:00")) == (
    activity.KILLED
  )


def test_overlapping_actions_capture_only_their_own_context(ctx):
  logger = logging.getLogger("kelso")
  previous = logger.level
  first, second = Context(), Context()
  a = Action(ctx, "first", started_by="test")
  b = Action(ctx, "second", started_by="test")
  first.run(a.__enter__)
  try:
    second.run(b.__enter__)
    try:
      first.run(logger.info, "line A")
      second.run(logger.info, "line B")
    finally:
      first.run(a.__exit__, None, None, None)
    second.run(logger.info, "after A")
  finally:
    second.run(b.__exit__, None, None, None)
  first_log = activity.read_run_log(ctx, a.log)
  second_log = activity.read_run_log(ctx, b.log)
  assert "line A" in first_log and "line B" not in first_log
  assert "line B" in second_log and "line A" not in second_log
  assert "after A" in second_log
  assert logger.level == previous
