import logging
import os

import pytest

from kelso.lib.logtab import LogTab


@pytest.fixture
def tab(tmp_path):
  return LogTab(tmp_path / "t.logtab")


def _values(entries: dict[str, LogTab.Entry]) -> dict[str, str]:
  return {k: e.value for k, e in entries.items()}


def test_entry_carries_timestamp(tab):
  tab.write("a", "1")
  entry = tab.read("a")
  assert entry is not None
  assert entry.value == "1"
  assert entry.ts.endswith("Z")
  assert entry.datetime.tzinfo is not None


def test_write_uses_atomic_append_and_retries_short_write(
  tmp_path, monkeypatch, caplog
):
  path = tmp_path / "t.logtab"
  path.touch()
  tab = LogTab(path)
  real_open = os.open
  real_write = os.write
  opened_with = []
  requested = []

  def recording_open(path, flags, mode):
    opened_with.append(flags)
    return real_open(path, flags, mode)

  def short_first_write(fd, data):
    requested.append(len(data))
    size = 4 if len(requested) == 1 else len(data)
    return real_write(fd, data[:size])

  monkeypatch.setattr("kelso.lib.logtab.os.open", recording_open)
  monkeypatch.setattr("kelso.lib.logtab.os.write", short_first_write)

  with caplog.at_level(logging.ERROR):
    tab.write("a", "value")

  assert opened_with[0] & os.O_APPEND
  assert requested[1] == requested[0] - 4
  assert tab.read("a").value == "value"
  assert "did not happen atomically" in caplog.text


def test_read_missing_key_is_none(tab):
  assert tab.read("nope") is None


def test_last_write_wins(tab):
  tab.write("a", "1")
  tab.write("a", "2")
  assert tab.read("a").value == "2"
  assert _values(tab.load()) == {"a": "2"}


def test_load_returns_all_live_keys(tab):
  tab.write("a", "1")
  tab.write("b", "2")
  assert _values(tab.load()) == {"a": "1", "b": "2"}


def test_scan_by_prefix(tab):
  tab.write("apps/x/config/u", "1")
  tab.write("apps/x/config/p", "2")
  tab.write("system/secrets/s", "3")
  assert _values(tab.scan("apps/x/")) == {
    "apps/x/config/u": "1",
    "apps/x/config/p": "2",
  }


def test_scan_by_suffix(tab):
  tab.write("routes/x/main", "41000")
  tab.write("routes/y/main", "41001")
  tab.write("apps/x/config/u", "alice")
  assert set(tab.scan(suffix="/main")) == {
    "routes/x/main",
    "routes/y/main",
  }


def test_clear_removes_matching_prefix(tab):
  tab.write("a/1", "x")
  tab.write("a/2", "y")
  tab.write("b/1", "z")
  tab.clear("a/")
  assert _values(tab.load()) == {"b/1": "z"}


def test_clear_no_match_is_noop(tab):
  tab.write("a", "1")
  tab.clear("zzz/")
  assert tab.read("a").value == "1"


def test_clear_is_prefix_based_not_exact(tab):
  tab.write("app", "1")
  tab.write("apple", "2")
  tab.clear("app")
  assert tab.load() == {}


def test_delete_is_exact_not_prefix(tab):
  tab.write("app", "1")
  tab.write("apple", "2")
  tab.delete("app")
  assert _values(tab.load()) == {"apple": "2"}


def test_delete_missing_key_is_noop(tab):
  tab.write("a", "1")
  tab.delete("missing")
  assert tab.read("a").value == "1"


def test_rewrite_after_delete(tab):
  tab.write("a", "1")
  tab.delete("a")
  tab.write("a", "2")
  assert tab.read("a").value == "2"


def test_state_persists_across_instances(tmp_path):
  path = tmp_path / "t.logtab"
  first = LogTab(path)
  first.write("a", "1")
  first.write("b", "2")
  assert first.read("b").value == "2"
  LogTab(path).delete("b")
  assert first.read("b").value == "2"
  first.refresh()
  assert first.read("b") is None

  reopened = LogTab(path)
  assert reopened.read("a").value == "1"
  assert reopened.read("b") is None
  assert _values(reopened.load()) == {"a": "1"}


def test_reopen_does_not_rewrite_header(tmp_path):
  path = tmp_path / "t.logtab"
  LogTab(path).write("a", "1")
  before = path.read_text()
  LogTab(path)
  assert path.read_text() == before
  assert before.count("# Format:") == 1


def test_history_is_append_only(tmp_path):
  path = tmp_path / "t.logtab"
  tab = LogTab(path)
  tab.write("a", "1")
  tab.write("a", "2")
  tab.delete("a")
  body = [ln for ln in path.read_text().splitlines() if ln and not ln.startswith("#")]
  assert len(body) == 3
  assert body[0].split("\t")[1:3] == ["set", "a"]
  assert body[1].split("\t")[1:3] == ["set", "a"]
  assert body[2].split("\t")[1:3] == ["del", "a"]


def test_fresh_file_loads_clean(tmp_path):
  path = tmp_path / "t.logtab"
  assert LogTab(path).load() == {}
  assert not path.exists()


def test_title_written_into_header(tmp_path):
  path = tmp_path / "t.logtab"
  LogTab(path, title="my table").write("a", "1")
  assert "# my table" in path.read_text()


def test_load_ignores_comments_and_blank_lines(tmp_path):
  path = tmp_path / "legacy.logtab"
  path.write_text(
    "# header\n"
    "\n"
    "# another comment\n"
    "2026-01-01T00:00:00-00:00\tset\ta\t1\n"
    "\n"
    "2026-01-01T00:00:01-00:00\tset\tb\t2\n"
  )
  assert _values(LogTab(path).load()) == {"a": "1", "b": "2"}


def test_load_skips_malformed_line(tmp_path, caplog):
  path = tmp_path / "bad.logtab"
  path.write_text(
    "# header\n"
    "2026-01-01T00:00:00-00:00\tset\ta\t1\n"
    "this-is-not-a-valid-record\n"
    "2026-01-01T00:00:01-00:00\tset\tb\t2\n"
  )

  assert _values(LogTab(path).load()) == {"a": "1", "b": "2"}
  assert "Skipping malformed logtab record" in caplog.text


def test_load_skips_record_with_bad_timestamp(tmp_path, caplog):
  path = tmp_path / "bad.logtab"
  path.write_text("yesterday\tset\ta\t1\n2026-01-01T00:00:01Z\tset\tb\t2\n")

  tab = LogTab(path)
  assert _values(tab.load()) == {"b": "2"}
  assert "Skipping malformed logtab record" in caplog.text


def test_load_skips_record_behind_nul_bytes(tmp_path, caplog):
  path = tmp_path / "crashed.logtab"
  path.write_bytes(
    b"2026-01-01T00:00:00Z\tset\ta\t1\n"
    + b"\x00" * 66
    + b"2026-01-01T00:00:02Z\tset\tb\t2\n"
  )

  tab = LogTab(path)
  assert _values(tab.load()) == {"a": "1"}
  assert "Skipping malformed logtab record" in caplog.text


@pytest.mark.parametrize(
  "key", ["", "has space", "bad!char", "x" * (LogTab.MAX_KEY_LENGTH + 1)]
)
def test_write_rejects_invalid_key(tab, key):
  with pytest.raises(ValueError):
    tab.write(key, "v")


@pytest.mark.parametrize(
  "key", ["a", "A9", "apps/io.p2net.x/config/name", "a-b_c.d", "gauge/vol/app/data/x"]
)
def test_write_accepts_valid_keys(tab, key):
  tab.write(key, "v")
  assert tab.read(key).value == "v"


def test_write_rejects_newline_in_value(tab):
  with pytest.raises(ValueError):
    tab.write("a", "line1\nline2")


def test_write_rejects_oversized_value(tab):
  with pytest.raises(ValueError):
    tab.write("a", "x" * (LogTab.MAX_VAL_LENGTH + 1))


def test_value_may_contain_tabs(tab):
  # The field separator is a tab, but values with tabs still round-trip
  # because load() splits with a bounded maxsplit.
  tab.write("a", "one\ttwo\tthree")
  assert tab.read("a").value == "one\ttwo\tthree"


def test_empty_value_round_trips(tab):
  tab.write("a", "")
  assert tab.read("a").value == ""
  assert _values(tab.load()) == {"a": ""}


def _data_lines(path):
  return [ln for ln in path.read_text().splitlines() if ln and not ln.startswith("#")]


def test_compact_rejects_negative_history(tab):
  with pytest.raises(ValueError, match="history must be >= 0"):
    tab.compact(-1)


def test_compact_noop_when_fewer_records_than_history(tab):
  tab.write("a", "1")
  tab.write("b", "2")
  before = tab.path.read_text()
  tab.compact(5)
  assert tab.path.read_text() == before


def test_compact_zero_collapses_overwrites(tab):
  tab.write("a", "1")
  tab.write("a", "2")
  tab.write("b", "1")
  tab.compact(0)
  assert _values(tab.load()) == {"a": "2", "b": "1"}
  body = _data_lines(tab.path)
  assert len(body) == 2
  assert {ln.split("\t")[2] for ln in body} == {"a", "b"}
  text = tab.path.read_text()
  assert text.startswith("# Compacted logtab at ")
  assert text.strip().endswith("# end compacted entries")
  assert not tab.path.with_name(tab.path.name + ".compact").exists()


def test_compact_preserves_last_timestamps(tmp_path):
  path = tmp_path / "t.logtab"
  path.write_text(
    "# header\n"
    "2026-01-01T00:00:00Z\tset\ta\t1\n"
    "2026-01-01T00:00:01Z\tset\ta\t2\n"
    "2026-01-01T00:00:02Z\tset\tb\t1\n"
  )
  LogTab(path).compact(0)
  by_key = {ln.split("\t")[2]: ln.split("\t") for ln in _data_lines(path)}
  assert by_key["a"][0] == "2026-01-01T00:00:01Z"
  assert by_key["a"][3] == "2"
  assert by_key["b"][0] == "2026-01-01T00:00:02Z"


def test_compact_backfills_keys_missing_from_tail(tmp_path):
  path = tmp_path / "t.logtab"
  path.write_text(
    "# header\n"
    "2026-01-01T00:00:00Z\tset\tquiet\t1\n"
    "2026-01-01T00:00:01Z\tset\tchatty\t1\n"
    "2026-01-01T00:00:02Z\tset\tchatty\t2\n"
    "2026-01-01T00:00:03Z\tset\tchatty\t3\n"
  )
  LogTab(path).compact(2)
  body = _data_lines(path)
  assert [ln.split("\t")[1:4] for ln in body] == [
    ["set", "quiet", "1"],
    ["set", "chatty", "2"],
    ["set", "chatty", "3"],
  ]
  assert _values(LogTab(path).load()) == {"quiet": "1", "chatty": "3"}
  assert [k for k, _ in LogTab(path).history()] == ["quiet", "chatty", "chatty"]


def test_compact_tail_delete_is_not_resurrected(tmp_path):
  path = tmp_path / "t.logtab"
  path.write_text(
    "# header\n"
    "2026-01-01T00:00:00Z\tset\ta\t1\n"
    "2026-01-01T00:00:01Z\tset\tb\t1\n"
    "2026-01-01T00:00:02Z\tdel\ta\t\n"
  )
  LogTab(path).compact(1)
  assert _values(LogTab(path).load()) == {"b": "1"}
  ops = [ln.split("\t")[1:3] for ln in _data_lines(path)]
  assert ops == [["set", "b"], ["del", "a"]]


def test_compact_clr_in_tail_does_not_backfill_cleared_keys(tmp_path):
  path = tmp_path / "t.logtab"
  path.write_text(
    "# header\n"
    "2026-01-01T00:00:00Z\tset\ta/1\tx\n"
    "2026-01-01T00:00:01Z\tset\ta/2\ty\n"
    "2026-01-01T00:00:02Z\tset\tb/1\tz\n"
    "2026-01-01T00:00:03Z\tclr\ta/\t\n"
  )
  LogTab(path).compact(1)
  assert _values(LogTab(path).load()) == {"b/1": "z"}
  ops = [ln.split("\t")[1:3] for ln in _data_lines(path)]
  assert ops == [["set", "b/1"], ["clr", "a/"]]


def test_compact_zero_drops_delete_history(tmp_path):
  path = tmp_path / "t.logtab"
  path.write_text(
    "# header\n"
    "2026-01-01T00:00:00Z\tset\ta\t1\n"
    "2026-01-01T00:00:01Z\tdel\ta\t\n"
    "2026-01-01T00:00:02Z\tset\tb\t1\n"
  )
  LogTab(path).compact(0)
  assert _data_lines(path)[0].split("\t")[1:4] == ["set", "b", "1"]
  assert _values(LogTab(path).load()) == {"b": "1"}


def test_write_after_compact_appends_past_end_comment(tab):
  tab.write("a", "1")
  tab.compact(0)
  tab.write("b", "2")
  text = tab.path.read_text()
  end = text.index("# end compacted entries")
  assert "\tset\tb\t2" in text[end:]
  assert _values(tab.load()) == {"a": "1", "b": "2"}


def _ops(path):
  return [ln.split("\t")[1:3] for ln in _data_lines(path)]


def test_auto_compact_skips_when_under_threshold(tmp_path):
  path = tmp_path / "t.logtab"
  tab = LogTab(path, auto_compact_size_bytes=10_000)
  tab.write("a", "1")
  tab.write("a", "2")
  assert _ops(path) == [["set", "a"], ["set", "a"]]
  assert "# Compacted logtab at " not in path.read_text()


def test_auto_compact_does_not_run_on_read(tmp_path):
  path = tmp_path / "t.logtab"
  path.write_text(
    "# header\n2026-01-01T00:00:00Z\tset\ta\t1\n2026-01-01T00:00:01Z\tset\ta\t2\n"
  )
  before = path.read_text()
  tab = LogTab(path, auto_compact_size_bytes=1)
  assert tab.read("a").value == "2"
  assert _values(tab.load()) == {"a": "2"}
  assert path.read_text() == before


def test_auto_compact_write_collapses_history(tmp_path):
  path = tmp_path / "t.logtab"
  path.write_text(
    "# header\n2026-01-01T00:00:00Z\tset\ta\t1\n2026-01-01T00:00:01Z\tset\ta\t2\n"
  )
  tab = LogTab(path, auto_compact_size_bytes=path.stat().st_size)
  tab.write("b", "1")
  assert _values(tab.load()) == {"a": "2", "b": "1"}
  assert _ops(path) == [["set", "a"], ["set", "b"]]
  text = path.read_text()
  assert text.startswith("# Compacted logtab at ")
  assert text.strip().endswith("# end compacted entries")


def test_auto_compact_delete_drops_dead_keys(tmp_path):
  path = tmp_path / "t.logtab"
  path.write_text(
    "# header\n"
    "2026-01-01T00:00:00Z\tset\ta\t1\n"
    "2026-01-01T00:00:01Z\tset\ta\t2\n"
    "2026-01-01T00:00:02Z\tset\tb\t1\n"
  )
  tab = LogTab(path, auto_compact_size_bytes=path.stat().st_size)
  tab.delete("b")
  assert _values(tab.load()) == {"a": "2"}
  assert _ops(path) == [["set", "a"]]


def test_auto_compact_clear_drops_matching_prefix(tmp_path):
  path = tmp_path / "t.logtab"
  path.write_text(
    "# header\n"
    "2026-01-01T00:00:00Z\tset\ta/1\tx\n"
    "2026-01-01T00:00:01Z\tset\ta/2\ty\n"
    "2026-01-01T00:00:02Z\tset\tb/1\tz\n"
  )
  tab = LogTab(path, auto_compact_size_bytes=path.stat().st_size)
  tab.clear("a/")
  assert _values(tab.load()) == {"b/1": "z"}
  assert _ops(path) == [["set", "b/1"]]


def test_logtab_files_are_owner_only(tmp_path):
  path = tmp_path / "secret.logtab"
  tab = LogTab(path)
  tab.write("a", "1")
  assert path.stat().st_mode & 0o777 == 0o600
  tab.compact(0)
  assert path.stat().st_mode & 0o777 == 0o600


def test_snapshot_reads_once_and_ignores_later_disk_writes(tmp_path):
  path = tmp_path / "t.logtab"
  tab = LogTab(path)
  tab.write("a/1", "x")
  tab.write("b/1", "y")

  snap = tab.snapshot()
  tab.write("a/1", "changed")
  tab.write("c/1", "new")

  assert snap.read("a/1").value == "x"
  assert snap.read("c/1") is None
  assert _values(snap.scan("a/")) == {"a/1": "x"}
  assert _values(snap.load()) == {"a/1": "x", "b/1": "y"}


def test_reader_sees_append_after_compaction_fails(tmp_path, monkeypatch):
  table = LogTab(tmp_path / "test.logtab", auto_compact_size_bytes=1)
  table.write("key", "before")
  before = table.snapshot()

  def fail_replace(*args):
    raise OSError("compaction failed")

  monkeypatch.setattr(os, "replace", fail_replace)
  with pytest.raises(OSError, match="compaction failed"):
    table.write("key", "after")
  assert table.read("key").value == "after"
  assert before.read("key").value == "before"


def test_ctx_requires_locks_for_writes_and_caches_reads(kelso_env, monkeypatch):
  from kelso.lib.config import load_config_file
  from kelso.lib.kelso import KelsoCtx

  ctx = KelsoCtx(load_config_file(kelso_env.config))

  assert ctx.activity_log.read("event") is None
  LogTab(ctx.config.activity_log).write("event", "external")
  assert ctx.activity_log.read("event").value == "external"

  reader = ctx.app_store("demo")
  assert reader.get_meta("x") is None
  assert not kelso_env.app_logtab("demo").exists()

  with ctx.app_lock("demo", "test") as store:
    store.set_meta("x", "before")
  # A handle kept past lock release still refuses writes.
  with pytest.raises(RuntimeError, match="demo.lock"):
    store.set_meta("x", "escaped")

  loads = 0
  real_records = LogTab._records

  def counting_records(self, at=None):
    nonlocal loads
    loads += 1
    return real_records(self, at)

  monkeypatch.setattr(LogTab, "_records", counting_records)

  assert reader.get_meta("x") == "before"
  assert reader.get_meta("x") == "before"
  assert loads == 1

  LogTab(kelso_env.app_logtab("demo")).write("meta/x", '"from-outside"')
  assert reader.get_meta("x") == "before"

  with ctx.app_lock("demo", "test") as store:
    assert store.get_meta("x") == "from-outside"
    with ctx.app_lock("demo", "nested") as nested:
      assert nested.get_meta("x") == "from-outside"
    assert loads == 2
    store.set_meta("x", "updated")
    store.set_meta("y", "another write")
    assert loads == 2
    assert reader.get_meta("x") == "updated"
    assert reader.get_meta("y") == "another write"
    assert loads == 3

  with ctx.kelso_lock("test") as db:
    db.set_subnet("demo", "10.0.0.0/24")
  assert ctx.kelso_db.get_subnet("demo") == "10.0.0.0/24"
  LogTab(kelso_env.db_path).write("subnets/demo", '"10.0.1.0/24"')
  assert ctx.kelso_db.get_subnet("demo") == "10.0.0.0/24"

  with ctx.kelso_lock("test") as db:
    assert db.get_subnet("demo") == "10.0.1.0/24"

  LogTab(kelso_env.app_logtab("demo")).write("meta/x", '"after-reload"')
  ctx.reload()
  assert reader.get_meta("x") == "after-reload"
