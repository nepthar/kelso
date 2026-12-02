"""A TOML document set out again for reading: keys aligned, inline tables that
share keys lined up as columns, and a line too long to read broken over
several. The result is lines of (kind, text) tokens for
`templates/tomlview.html`, so punctuation can be drawn fainter than what it
holds. Every key, value and comment is drawn as its author wrote it, in the
order they wrote it; only the spacing and the line breaks are this module's.
tomllib says whether the text is TOML at all. A broken inline table is TOML
1.1, so what this draws is for reading, not for loading.
"""

import re
import tomllib
from itertools import groupby

WIDE = 100
INDENT = 4
CLOSE = {"[": "]", "{": "}"}
BLANK = (None, None, None)
REF = re.compile(r"(\$\{[^}]*\})")

# A comment, a line break, a bracket, comma or equals, or a word: a run of
# quoted strings and anything else that is none of those.
ATOM = re.compile(
  r"""(?P<c>\#[^\n]*) | (?P<n>\n) | (?P<p>[\[\]{},=])
  | (?P<w>(?: \"{3}(?:\\.|[^\\])*?\"{3,5} | '{3}.*?'{3,5}
      | "(?:\\.|[^"\\\n])*" | '[^'\n]*' | [^\s\#\[\]{},="'] )+)""",
  re.X | re.S,
)

# Token kinds: p punctuation, k key, h table header, s string, r a ${reference}
# in one, v any other value, c comment, and "" for spacing.


def parse(text, marks=()):
  """(lines, None), or (None, why not) if `text` is not valid TOML.

  A line is its tokens with the level and sentences of the `marks` it gave rise
  to: kelsod's access items, each with the manifest key path it comes from."""
  if not (text or "").strip():
    return None, None
  try:
    tomllib.loads(text)
  except ValueError as e:
    return None, str(e)
  out = []
  for name, opening, comment, rows in _tables(text.replace("\r\n", "\n")):
    path = ()
    if name is not None:
      path = _parts(name)
      # A comment right above a header stays right above it.
      above = [kind for kind, _ in out[-1]["tokens"] if kind] if out else []
      if above[:1] not in ([], ["c"]):
        _put(out, None, False, [])
      closing = CLOSE["["] * len(opening)
      header = [("p", opening), ("h", name), ("p", closing), *_trail(comment)]
      _put(out, path, False, header)
    _body(out, rows, 0, path)
  while out and not out[-1]["tokens"]:
    out.pop()
  _mark(out, marks)
  return [{k: line[k] for k in ("level", "title", "tokens")} for line in out], None


def _mark(lines, marks):
  for line in lines:
    line.update(level="", title="")
  keyed = [line for line in lines if line["path"] is not None]
  for mark in marks:
    source = tuple(mark.get("source") or ())
    if not source or mark.get("level") not in ("danger", "caution"):
      continue
    hits = [line for line in keyed if line["path"][: len(source)] == source]
    if not hits:
      # Written inside a one-line value: the line that holds it.
      holders = [
        line
        for line in keyed
        if line["entry"] and source[: len(line["path"])] == line["path"]
      ]
      deepest = max((len(line["path"]) for line in holders), default=0)
      hits = [line for line in holders if len(line["path"]) == deepest]
    for line in hits:
      if mark["level"] == "danger" or not line["level"]:
        line["level"] = mark["level"]
      line["title"] = "\n".join(filter(None, [line["title"], mark.get("summary", "")]))


def _atoms(text):
  """The document's atoms as (kind, text), last first, to pop from the end."""
  atoms = []
  for m in ATOM.finditer(text):
    atoms.append((m.group() if m.lastgroup in "np" else m.lastgroup, m.group()))
  atoms.reverse()
  return atoms


def _tables(text):
  """(name, opening bracket, comment, rows) per table; the root's name is None."""
  at = _atoms(text)
  tables = [(None, "", None, _rows(at))]
  while at:
    opening = ""
    while at[-1][0] == "[":
      opening += at.pop()[1]
    name = _words(at)
    while at and at[-1][0] == "]":
      at.pop()
    comment = at.pop()[1] if at and at[-1][0] == "c" else None
    tables.append((name, opening, comment, _rows(at)))
  return tables


def _rows(at, close=None):
  """Read (key, value, comment) rows up to `close`, or to the next table header.

  A row with no value is a comment on a line of its own, or a blank line. An
  array's rows have no key."""
  rows, fresh = [], True
  while at:
    kind, text = at[-1]
    if close is None and fresh and kind == "[":
      break
    if kind in ("w", "[", "{"):
      key = None
      if close != "]":
        key = _words(at)
        at.pop()
      rows.append((key, _value(at), None))
      fresh = False
      continue
    at.pop()
    if kind == close:
      break
    if kind == "\n":
      if close is None and fresh and rows and rows[-1] != BLANK:
        rows.append(BLANK)
      fresh = True
    elif kind == "c":
      if fresh:
        rows.append((None, None, text.rstrip()))
      else:
        rows[-1] = (*rows[-1][:2], text.rstrip())
      if at and at[-1][0] == "\n":
        at.pop()
      fresh = True
  return rows


def _value(at):
  """A scalar as written, or (opening bracket, rows) for an array or inline table."""
  kind = at[-1][0]
  if kind in CLOSE:
    at.pop()
    return kind, _rows(at, CLOSE[kind])
  return _words(at, " ")


def _words(at, between=""):
  words = []
  while at and at[-1][0] == "w":
    words.append(at.pop()[1])
  return between.join(words)


def _parts(key):
  """A key as written (`a."b c".d`) as its path."""
  path, at = [], tomllib.loads(f"{key} = 0")
  while isinstance(at, dict):
    ((name, at),) = at.items()
    path.append(name)
  return tuple(path)


def _put(out, path, entry, tokens):
  """Add a line, and one more for each line break inside a string."""
  out.append({"path": path, "entry": entry, "tokens": []})
  for kind, text in tokens:
    first, *rest = text.split("\n")
    if first:
      out[-1]["tokens"].append((kind, first))
    for part in rest:
      tokens = [(kind, part)] if part else []
      out.append({"path": path, "entry": entry, "tokens": tokens})


def _trail(comment):
  return [("", "  "), ("c", comment)] if comment else []


def _body(out, rows, indent, path, comma=False):
  for blank, run in groupby(rows, lambda row: row == BLANK):
    if blank:
      _put(out, None, False, [])
    else:
      _run(out, list(run), indent, path, comma)


def _run(out, rows, indent, path, comma):
  """Rows with their keys aligned, and as columns if they are records."""
  valued = [(k or "", v) for k, v, _ in rows if v is not None]
  pad = max((len(k) for k, _ in valued), default=0)
  space = [("", " " * indent)]
  columns = _columns([v for _, v in valued], indent + (pad + 3 if pad else 0) + comma)
  for key, value, comment in rows:
    if value is None:
      _put(out, path, False, [*space, ("c", comment)])
      continue
    here, head, used = path, list(space), indent + comma
    if key is not None:
      here = (*path, *_parts(key))
      head += [("k", key), ("", " " * (pad - len(key))), ("p", " = ")]
      used += pad + 3
    tail = [("p", ",")] * comma + _trail(comment)
    flat = _record(value, columns) if columns else _flat(value)
    whole = isinstance(value, str) or not value[1]
    if flat is not None and (whole or used + _width(flat) <= WIDE):
      _put(out, here, True, [*head, *flat, *tail])
    else:
      _put(out, here, True, [*head, ("p", value[0])])
      _body(out, value[1], indent + INDENT, here, True)
      _put(out, here, True, [*space, ("p", CLOSE[value[0]]), *tail])


def _flat(value):
  """A value's tokens on one line, or None if a comment in it needs its own."""
  if isinstance(value, str):
    return _scalar(value)
  bracket, rows = value
  out = []
  for key, inner, comment in rows:
    cell = None if comment else _flat(inner)
    if cell is None:
      return None
    out += [("p", ", ")] * bool(out) + _cell(key, cell)
  if bracket == "{" and rows:
    return [("p", "{ "), *out, ("p", " }")]
  return [("p", bracket), *out, ("p", CLOSE[bracket])]


def _cell(key, tokens):
  return tokens if key is None else [("k", key), ("p", " = "), *tokens]


def _scalar(text):
  quote = next((q for q in ('"""', "'''", '"', "'") if text.startswith(q)), "")
  if not quote:
    return [("v", text)]
  parts = REF.split(text[len(quote) : -len(quote)])
  body = [("r" if i % 2 else "s", part) for i, part in enumerate(parts) if part]
  return [("p", quote), *body, ("p", quote)]


def _width(tokens):
  return sum(len(text) for _, text in tokens)


def _columns(values, used):
  """The shared keys of two or more one-line records and each one's width, or
  None if these are not records or lining them up would run too wide."""
  if len(values) < 2:
    return None
  for value in values:
    if isinstance(value, str) or value[0] != "{" or not value[1]:
      return None
    if any(c or not isinstance(v, str) or "\n" in v for _, v, c in value[1]):
      return None
  records = [_cells(value) for value in values]
  keys = list(dict.fromkeys(k for record in records for k in record))
  if len(keys) == sum(len(record) for record in records):
    return None
  columns = {k: max(_width(r[k]) for r in records if k in r) + 2 for k in keys}
  if any(used + _width(_record(value, columns)) > WIDE for value in values):
    return None
  return columns


def _cells(value):
  return {k: _cell(k, _scalar(v)) for k, v, _ in value[1]}


def _record(value, columns):
  """An inline table with each key in its column; a key it lacks leaves a gap."""
  cells = _cells(value)
  last = max(i for i, k in enumerate(columns) if k in cells)
  out = [("p", "{ ")]
  for i, (key, width) in enumerate(columns.items()):
    if i > last:
      break
    cell = cells.get(key, []) + [("p", ",")] * (key in cells and i < last)
    out += [*cell, ("", " " * (width - _width(cell)) if i < last else "")]
  return [*out, ("p", " }")]
