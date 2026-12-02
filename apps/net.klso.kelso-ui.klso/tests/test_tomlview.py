import tomllib

import tomlview


def text(source):
  lines, error = tomlview.parse(source)
  assert error is None
  return "\n".join("".join(part for _, part in line["tokens"]) for line in lines)


def test_keys_align_and_comments_stay_where_they_were_written():
  out = text(
    '# top\n\n[app] # about\nversion="1" # v\n# why\ndisplay_name = "a # b"\n'
    'hosts = [\n "a", # the api\n # soon\n "b",\n]\n'
  )
  assert out == (
    '# top\n\n[app]  # about\nversion      = "1"  # v\n# why\n'
    'display_name = "a # b"\n'
    'hosts        = [\n    "a",  # the api\n    # soon\n    "b",\n]'
  )


def test_values_are_drawn_as_written():
  source = (
    "mode = 0o755\nbig  = 1_000_000\nwhen = 1979-05-27T07:32:00Z\n"
    "cmd  = '''\nsed 's/\\n//'\n\nls\n'''\n"
    'esc  = """\na\\\\b\n"""\n'
    '[""]\n"a b".c = 1'
  )
  assert text(source) == source.replace('\n[""]', '\n\n[""]')


def test_blank_lines_stay_and_tables_keep_their_order():
  source = "k = 1\n\n# net\nlonger = 2\n\n[b]\nx = 1\n# about a.c\n[a.c]\ny = 1"
  assert text(source + "\n\n\n") == source


def test_inline_tables_sharing_keys_line_up_as_columns():
  out = text(
    '[v]\nui = { kind = "app", src = "ui" }\ntls = { desc = "c", kind = "d" }\n'
  )
  assert out.splitlines()[1:] == [
    'ui  = { kind = "app", src = "ui" }',
    'tls = { kind = "d",               desc = "c" }',
  ]


def test_a_line_too_long_is_broken_open_and_short_ones_mean_the_same():
  long = "x" * 90
  out = text(
    f'cmd = ["a", "{long}"]\nenv = {{ A = "{long}", B = 1 }}\n[[job]]\nn = 1\n'
  )
  assert f'cmd = [\n    "a",\n    "{long}",\n]' in out
  assert f'env = {{\n    A = "{long}",\n    B = 1,\n}}' in out
  short = '[run.main]\nimage = "i"\nports = [1, 2]\n[run.main.env]\nA = true\n'
  assert tomllib.loads(text(short)) == tomllib.loads(short)


def test_references_and_numbers_are_tokens_of_their_own():
  lines, _ = tomlview.parse('a = "x ${b.c} y"\nn = 3\n')
  tokens = [token for line in lines for token in line["tokens"]]
  assert ("r", "${b.c}") in tokens and ("s", "x ") in tokens and ("v", "3") in tokens


def marked(source, *marks):
  lines, _ = tomlview.parse(
    source, [{"source": s, "level": lv, "summary": s[-1]} for lv, s in marks]
  )
  return [
    (line["level"], "".join(part for _, part in line["tokens"]).strip())
    for line in lines
    if line["level"]
  ]


def test_the_line_an_access_item_comes_from_is_marked_with_its_level():
  source = (
    '[app]\nversion = "1"\n[volumes]\nmedia = { kind = "host" }\n'
    '[connections.admin]\nkind = "kelso.admin"\n'
    "[run.main]\ncompose = { privileged = true }\n"
  )
  assert marked(
    source,
    ("caution", ["volumes", "media"]),
    ("danger", ["connections", "admin"]),
    ("danger", ["run", "main", "compose", "privileged"]),
    ("caution", ["app", "network_mode"]),
    ("info", ["app", "version"]),
  ) == [
    ("caution", 'media = { kind = "host" }'),
    ("danger", "[connections.admin]"),
    ("danger", 'kind = "kelso.admin"'),
    ("danger", "compose = { privileged = true }"),
  ]


def test_a_mark_covers_every_line_of_an_entry_broken_open_and_danger_wins():
  long = "x" * 95
  source = f'[run.main.ports]\ndns = {{ port = "53/udp", desc = "{long}" }}\n'
  ports = ["run", "main", "ports", "dns"]
  hits = marked(source, ("caution", ports), ("danger", ports))
  assert [level for level, _ in hits] == ["danger"] * 4
  assert hits[0][1] == "dns = {" and hits[-1][1] == "}"


def test_text_that_is_not_toml_comes_back_with_why():
  lines, error = tomlview.parse("not toml")
  assert lines is None and "line 1" in error
  assert tomlview.parse("") == (None, None)
