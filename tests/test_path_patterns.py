import pytest

from kelso.lib.path_patterns import matches_every_path, path_matches, pattern_problem


@pytest.mark.parametrize(
  "pattern, path, ignore_case, matched",
  [
    ("/Items/*/Images/**", "/Items/1f2e/Images/Primary", False, True),
    ("/Items/*/Images/**", "/Items/1f2e/Images", False, True),
    ("/Items/*/Images/**", "/Items/1f2e/Images/", False, True),
    ("/Items/*/Images/**", "/Items/1f2e/Imagesx", False, False),
    ("/Items/*/Images/**", "/Items/a/b/Images/x", False, False),
    ("/Videos/*/stream", "/Videos/9/stream", False, True),
    ("/Videos/*/stream", "/Videos/9/stream.mp4", False, False),
    ("/Videos/*/stream.*", "/Videos/9/stream.mp4", False, True),
    ("/Videos/*/stream.*", "/Videos/9/stream", False, False),
    ("/System/Info/Public", "/System/Info/Public", False, True),
    ("/System/Info/Public", "/system/info/public", False, False),
    ("/System/Info/Public", "/system/info/public", True, True),
    ("/System/Info/Public", "/System/Info/Public/x", False, False),
    ("/", "/", False, True),
    ("/", "/web", False, False),
    ("/web/", "/web/", False, True),
    ("/web/", "/web", False, False),
    ("/a*b*c", "/abc", False, True),
    ("/a*b*c", "/axxbyyc", False, True),
    ("/a*b*c", "/acb", False, False),
    ("/ab*ba", "/aba", False, False),
    ("/x", "x", False, False),
  ],
)
def test_a_pattern_matches_whole_segments(pattern, path, ignore_case, matched):
  assert pattern_problem(pattern) is None
  assert path_matches(pattern, path, ignore_case) is matched


@pytest.mark.parametrize(
  "pattern, every",
  [("/**", True), ("/*/**", True), ("/*", False), ("/a/**", False)],
)
def test_a_pattern_that_matches_every_path_is_known(pattern, every):
  assert matches_every_path(pattern) is every


def test_matching_takes_linear_time_on_a_long_path():
  assert not path_matches("/*a*a", "/" + "a" * 100_000 + "b")
