import re
from pathlib import Path

import pytest
import settings

STATIC = Path(__file__).parent.parent / "ui" / "static"
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
each_theme = pytest.mark.parametrize("name", settings.THEMES)

# What a theme must set, each with one job (visual-direction.md, "Colors").
# kelso.css derives the terminal's own from the well's.
TOKENS = (
  # surfaces: the page, cards and bars, title strips and hairlines, a card's foot
  "--ground",
  "--panel",
  "--strip",
  "--foot",
  # borders: cards and buttons, then inputs
  "--line",
  "--line-strong",
  # text: content, descriptions, labels
  "--ink",
  "--ink-2",
  "--ink-3",
  # links and the primary button, and its face
  "--link",
  "--primary-wash",
  # healthy, unhealthy, failed or destructive, the mark for stopped
  "--ok",
  "--warning",
  "--danger",
  "--off",
  # the highlight behind a manifest's line that is a danger, or a caution
  "--danger-wash",
  "--caution-wash",
  # needs the operator: a fill, the type on it, the highlight behind a value
  "--attention",
  "--attention-ink",
  "--attention-wash",
  "--notice",
  "--notice-line",
  # terminals and logs: ground, text, dim text
  "--well",
  "--well-fg",
  "--well-dim",
  # a manifest's text: keys, comments, numbers and booleans, ${references}
  "--code-key",
  "--code-comment",
  "--code-number",
  "--code-ref",
  # the terminal's sixteen colors: black red green yellow blue magenta cyan
  # white, then the bright eight. Drawn on --well.
  *(f"--ansi-{i}" for i in range(16)),
)


def _theme(name):
  text = (STATIC / "themes" / f"{name}.css").read_text()
  text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
  rules = re.findall(r"([^{}]+)\{([^{}]*)\}", text)
  assert len(rules) == 1, f"{name}.css should be one rule, found {len(rules)}"
  selector, body = rules[0]
  assert selector.strip() == ":root"
  decls = {}
  for decl in filter(None, (d.strip() for d in body.split(";"))):
    prop, _, value = decl.partition(":")
    decls[prop.strip()] = value.strip()
  return decls


def _luminance(hex_color):
  def channel(v):
    v /= 255
    return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

  r, g, b = (int(hex_color[i : i + 2], 16) for i in (1, 3, 5))
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a, b):
  hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
  return (hi + 0.05) / (lo + 0.05)


def test_every_theme_has_a_file_and_every_file_is_a_theme():
  assert {p.stem for p in (STATIC / "themes").glob("*.css")} == set(settings.THEMES)


@each_theme
def test_a_theme_sets_every_token_and_nothing_else(name):
  decls = _theme(name)
  assert decls.get("color-scheme") in ("dark", "light")
  assert set(decls) - {"color-scheme"} == set(TOKENS)
  for token in TOKENS:
    # Hex so this file can check contrast.
    assert HEX.match(decls[token]), f"{token}: {decls[token]}"


@each_theme
def test_a_theme_is_legible(name):
  t = _theme(name)
  floors = {
    ("--ink", "--ground"): 7.0,
    ("--ink", "--panel"): 7.0,
    ("--ink", "--strip"): 7.0,
    ("--ink", "--foot"): 7.0,
    ("--ink", "--notice"): 7.0,
    ("--well-fg", "--well"): 7.0,
    ("--well-dim", "--well"): 4.5,
    ("--ink-2", "--panel"): 4.5,
    ("--ink-2", "--strip"): 4.5,
    ("--ink-3", "--ground"): 4.5,
    ("--ink-3", "--panel"): 4.5,
    ("--ink-3", "--strip"): 4.5,
    ("--link", "--ground"): 4.5,
    ("--link", "--panel"): 4.5,
    ("--link", "--primary-wash"): 4.5,
    # Attention is a fill, never text: what must read is the type on it.
    ("--attention-ink", "--attention"): 4.5,
    ("--ink", "--attention-wash"): 7.0,
    # A status word's color, and the mark for stopped.
    ("--ok", "--panel"): 4.5,
    ("--warning", "--panel"): 4.0,
    ("--danger", "--panel"): 4.5,
    ("--danger", "--notice"): 4.5,
    ("--off", "--panel"): 2.5,
    # A manifest's text, on the card and on a marked line.
    **{
      (text, under): 4.5
      for text in (
        "--ink-3",
        "--code-key",
        "--code-comment",
        "--code-number",
        "--code-ref",
      )
      for under in ("--panel", "--danger-wash", "--caution-wash")
    },
  }
  low = {
    f"{a} on {b}": round(contrast(t[a], t[b]), 2)
    for (a, b), floor in floors.items()
    if contrast(t[a], t[b]) < floor
  }
  assert not low, low


@each_theme
def test_a_themes_terminal_is_legible(name):
  t = _theme(name)
  own = {7, 15} if _luminance(t["--well"]) > 0.5 else {0}
  low = {}
  for i in set(range(16)) - own:
    floor = 3.0 if i >= 8 else 4.5
    ratio = contrast(t[f"--ansi-{i}"], t["--well"])
    if ratio < floor:
      low[f"--ansi-{i}"] = round(ratio, 2)
  assert not low, f"on --well: {low}"


def test_the_layout_stylesheet_has_no_colors_of_its_own():
  css = re.sub(r"/\*.*?\*/", "", (STATIC / "kelso.css").read_text(), flags=re.S)
  assert not re.findall(r"#[0-9a-fA-F]{3,8}\b", css)


def test_the_light_theme_is_the_documented_one():
  doc = (STATIC.parent.parent / "visual-direction.md").read_text()
  table = doc.split("## Colors")[1].split("Rules:")[0]
  documented = {
    row.split("|")[1].strip(): re.findall(r"#[0-9A-Fa-f]{6}", row)
    for row in table.splitlines()
    if row.startswith("| ") and "#" in row
  }
  t = _theme("light")
  for name, values in documented.items():
    names = {
      "notice": ("notice", "notice-line"),
      "well": ("well", "well-fg", "well-dim"),
    }
    for token, value in zip(names.get(name, (name,)), values, strict=True):
      assert t[f"--{token}"].lower() == value.lower(), token


def test_every_page_links_the_theme(client, anon, fake):
  for page in (client.get("/volumes"), anon.get("/login")):
    head = page.text.split("</head>")[0]
    assert "/static/themes/light.css?v=" in head
