from pathlib import Path

import pytest

from kelso.lib.apps import AppID
from kelso.lib.manifest import Manifest, parse_manifest
from kelso.lib.manifest_diff import Change, ManifestDiff, compare_manifests

BASE = """\
[app]
version = "1"
network_mode = "restrict"

[run.main]
image = "alpine"
"""


def _manifest(text: str) -> Manifest:
  return parse_manifest(text.encode(), AppID("demo"), Path("manifest.toml"))


def test_a_version_bump_changes_only_the_version():
  text = BASE + '[run.worker]\nimage = "python"\n'
  diff = compare_manifests(_manifest(text), _manifest(text.replace('"1"', '"2"')))
  assert diff == ManifestDiff(changed={("app", "version"): Change("1", "2")})


def test_comments_table_order_and_explicit_defaults_do_not_matter():
  second = _manifest("""
[run.main]
restart = "yes"
image = "alpine" # same image

[app]
network_mode = "restrict"
run_group = "app"
version = "1"
""")
  assert not compare_manifests(_manifest(BASE), second)


def test_renames_keep_each_whole_table_and_its_mount():
  text = BASE + 'volumes.data = "/data"\n[volumes.data]\nkind = "data"\n'
  first = _manifest(text)
  second = _manifest(text.replace("volumes.data", "volumes.books"))
  diff = compare_manifests(first, second)
  assert diff.added == {
    ("run", "main", "volumes", "books"): "/data",
    ("volumes", "books"): {"kind": "data", "desc": "", "readonly": False},
  }
  assert diff.removed == {
    ("run", "main", "volumes", "data"): "/data",
    ("volumes", "data"): {"kind": "data", "desc": "", "readonly": False},
  }
  assert not diff.changed


def test_optional_fields_and_nested_properties_have_sorted_paths():
  first = _manifest(BASE + 'cmd = ["sleep", "1"]\nenv = { Z = "old", A = "old" }')
  second = _manifest(BASE + 'cpus = 0.5\nenv = { A = "new", Z = "new" }')
  diff = compare_manifests(first, second)
  assert diff.added == {("run", "main", "cpus"): 0.5}
  assert diff.removed == {("run", "main", "cmd"): ["sleep", "1"]}
  assert list(diff.changed) == [("run", "main", "env", k) for k in ("A", "Z")]
  assert all(change == Change("old", "new") for change in diff.changed.values())


@pytest.mark.parametrize(
  ("before", "after"),
  [
    ('["one", "two"]', '["two", "one"]'),
    ('["one"]', '["one", "two"]'),
    ("true", "1"),
    ("[{ flag = true }]", "[{ flag = 1 }]"),
    ('{ name = "x" }', '"x"'),
  ],
)
def test_lists_and_type_changes_are_whole_values(before, after):
  key = 'compose."some.option" = '
  first, second = (_manifest(BASE + key + value) for value in (before, after))
  diff = compare_manifests(first, second)
  assert diff == ManifestDiff(
    changed={
      ("run", "main", "compose", "some.option"): Change(
        first.run["main"].compose["some.option"],
        second.run["main"].compose["some.option"],
      )
    }
  )


def test_implicit_app_volume_and_awaited_unit_defaults():
  text = (
    BASE
    + """
[volumes.app]
kind = "app"
[run.build]
image = "alpine"
startup_await = true
"""
  )
  implied = _manifest(text)
  explicit = _manifest(
    text.replace("[run.build]", 'src = "app"\nreadonly = true\n[run.build]')
    + 'restart = "no"'
  )
  assert not compare_manifests(implied, explicit)
  added = compare_manifests(_manifest(BASE), implied).added
  assert added["volumes", "app"]["readonly"] is True
  assert added["volumes", "app"]["src"] == "app"
  assert added["run", "build"]["restart"] == "no"

  once = _manifest(text.replace("startup_await = true", 'restart = "no"'))
  assert compare_manifests(once, implied) == ManifestDiff(
    changed={("run", "build", "startup_await"): Change(False, True)}
  )
