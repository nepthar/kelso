"""A TOML document set out again for reading: keys aligned, inline tables that
share keys lined up as columns, and a line too long to read broken over
several. The result is a list of (kind, text) tokens for
`templates/tomlview.html`, so punctuation can be drawn fainter than what it
holds. Every value comes from tomllib; this module finds where the statements
and comments are. A broken inline table is TOML 1.1, so what this draws is for
reading, not for loading.
"""

import json
import re
import tomllib

WIDE = 100
INDENT = 4
BARE = re.compile(r"[A-Za-z0-9_-]+")

REF = re.compile(r"(\$\{[^}]*\})")

# Token kinds: p punctuation, k key, h table header, s string, r a ${reference}
# in one, v a number or boolean, c comment, and "" for spacing. While the text
# is being set out, an "@e" or "@h" token carries the key path of the entry or
# table header whose line it starts; `_marked` takes them out again.


def parse(text, marks=()):
  """(lines, None), or (None, why not) if `text` is not valid TOML.

  A line is its tokens with the level and sentences of the `marks` it gave rise
  to: kelsod's access items, each with the manifest key path it comes from."""
  if not (text or "").strip():
    return None, None
  try:
    tomllib.loads(text)
    out = []
    _table(out, _tree(text), ())
  except ValueError as e:
    return None, str(e)
  lines = _marked(out, marks)
  while lines and not lines[-1]["tokens"]:
    lines.pop()
  return lines, None


def _marked(out, marks):
  lines = [{"path": None, "entry": False, "tokens": []}]
  for kind, text in out:
    if kind.startswith("@"):
      lines[-1].update(path=text, entry=kind == "@e")
      continue
    first, *rest = text.split("\n")
    if first:
      lines[-1]["tokens"].append((kind, first))
    for part in rest:
      # A string that runs over lines is still its entry; a line break is not.
      inherit = lines[-1] if kind else {"path": None, "entry": False}
      lines.append({**inherit, "tokens": [(kind, part)] if part else []})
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
  return [{k: line[k] for k in ("level", "title", "tokens")} for line in lines]


def _lines(text):
  """Yield (key, body, comments) per statement; a value may span several lines."""
  key, code, comments, depth, quote, i = None, [], [], 0, "", 0
  while i < len(text):
    c = text[i]
    step = 1
    if quote:
      if c == "\\" and quote[0] == '"':
        step = 2
      elif text.startswith(quote, i):
        step = len(quote)
        # A multi-line string may end in up to two quotes of its own.
        while len(quote) == 3 and text.startswith(quote[0], i + step):
          step += 1
        quote = ""
    elif c == "#":
      end = text.find("\n", i)
      end = len(text) if end < 0 else end
      comments.append(text[i + 1 : end].removeprefix(" ").rstrip())
      i = end
      continue
    elif c in "\"'":
      quote = c * 3 if text.startswith(c * 3, i) else c
      step = len(quote)
    elif c in "[{":
      depth += 1
    elif c in "]}":
      depth -= 1
    elif c == "=" and depth == 0 and key is None:
      key, code = "".join(code).strip(), []
      i += 1
      continue
    elif c == "\n" and depth == 0:
      yield key, "".join(code).strip(), comments
      key, code, comments = None, [], []
      i += 1
      continue
    code.append(text[i : i + step])
    i += step
  yield key, "".join(code).strip(), comments


def _tree(text):
  """Tables as nodes holding (key, value, comment lines); a key of None is a
  comment standing alone."""
  root = _node("")
  latest = {(): root}
  node, pending = root, []
  for key, body, comments in _lines(text):
    if not body:
      if comments:
        pending += comments
      elif pending:
        node["entries"].append((None, None, pending))
        pending = []
      continue
    if key is None:
      node = _open(latest, *_header(body))
      node["comments"] += pending + comments
    else:
      value = tomllib.loads(f"v = {body}")["v"]
      node["entries"].append((key, value, pending + comments))
    pending = []
  if pending:
    node["entries"].append((None, None, pending))
  return root


def _node(name):
  return {
    "name": name,
    "index": None,
    "declared": False,
    "comments": [],
    "entries": [],
    "children": [],
  }


def _header(body):
  """A `[a.b]` or `[[a.b]]` line as (path, is an array's item)."""
  path, array, at = [], False, tomllib.loads(body)
  while at:
    ((name, at),) = at.items()
    path.append(name)
    if isinstance(at, list):
      array, at = True, at[0]
  return tuple(path), array


def _open(latest, path, array):
  for depth in range(1, len(path) + 1):
    here, parent = path[:depth], latest[path[: depth - 1]]
    item = array and depth == len(path)
    if here in latest and not item:
      continue
    node = _node(path[depth - 1])
    if item:
      same = [c for c in parent["children"] if c["name"] == node["name"]]
      node["index"] = len(same) + 1
      for stale in [p for p in latest if p[:depth] == here]:
        del latest[stale]
    parent["children"].append(node)
    latest[here] = node
  latest[path]["declared"] = True
  return latest[path]


def _key(name):
  return name if BARE.fullmatch(name) else json.dumps(name, ensure_ascii=False)


def _comments(out, lines):
  for line in lines:
    out += [("c", f"# {line}".rstrip()), ("", "\n")]


def _table(out, node, above):
  path = (*above, node["name"]) if node["name"] else ()
  if node["declared"]:
    if out and [text for _, text in out[-2:]] != ["\n", "\n"]:
      out.append(("", "\n"))
    _comments(out, node["comments"])
    opening, closing = ("[[", "]]") if node["index"] else ("[", "]")
    name = ".".join(_key(part) for part in path)
    out += [("@h", path), ("p", opening), ("h", name), ("p", closing), ("", "\n")]
  _entries(out, node["entries"], 0, path=path)
  for child in node["children"]:
    _table(out, child, path)


def _parts(key):
  """A key as written (`a."b c".d`) as its path."""
  path, at = [], tomllib.loads(f"{key} = 0")
  while isinstance(at, dict):
    ((name, at),) = at.items()
    path.append(name)
  return tuple(path)


def _entries(out, entries, indent, comma=False, path=()):
  """`key = value` lines with the keys aligned, and as columns if they are records."""
  keyed = [(k, v) for k, v, _ in entries if k is not None]
  pad = max((len(k) for k, _ in keyed), default=0)
  columns = _columns(keyed, indent + pad + 3)
  for key, value, comments in entries:
    if key is None:
      _comments(out, comments)
      out.append(("", "\n"))
      continue
    for line in comments:
      out += [("", " " * indent), ("c", f"# {line}".rstrip()), ("", "\n")]
    here = (*path, *_parts(key))
    out += [("@e", here), ("", " " * indent), ("k", key)]
    out += [("", " " * (pad - len(key))), ("p", " = ")]
    if columns:
      out += _record(value, columns)
    else:
      _value(out, value, indent, indent + pad + 3, here)
    out += [("p", ",")] * comma + [("", "\n")]


def _value(out, value, indent, used, path):
  """A value on its line if it fits after `used` columns, else broken open."""
  flat = _inline(value)
  if used + _width(flat) <= WIDE or not isinstance(value, dict | list) or not value:
    out += flat
  elif isinstance(value, dict):
    out += [("p", "{"), ("", "\n")]
    inner = [(_key(k), v, ()) for k, v in value.items()]
    _entries(out, inner, indent + INDENT, True, path)
    out += [("@e", path), ("", " " * indent), ("p", "}")]
  else:
    out += [("p", "["), ("", "\n")]
    for item in value:
      out += [("@e", path), ("", " " * (indent + INDENT))]
      _value(out, item, indent + INDENT, indent + INDENT, path)
      out += [("p", ","), ("", "\n")]
    out += [("@e", path), ("", " " * indent), ("p", "]")]


def _inline(value):
  if isinstance(value, dict):
    if not value:
      return [("p", "{}")]
    out = [("p", "{ ")]
    for i, (k, v) in enumerate(value.items()):
      out += [("p", ", ")] * bool(i) + [("k", _key(k)), ("p", " = "), *_inline(v)]
    return [*out, ("p", " }")]
  if isinstance(value, list):
    out = [("p", "[")]
    for i, v in enumerate(value):
      out += [("p", ", ")] * bool(i) + _inline(v)
    return [*out, ("p", "]")]
  if isinstance(value, str):
    if "\n" in value and '"""' not in value and "\\" not in value:
      return [("p", '"""'), *_string("\n" + value), ("p", '"""')]
    return [
      ("p", '"'),
      *_string(json.dumps(value, ensure_ascii=False)[1:-1]),
      ("p", '"'),
    ]
  if isinstance(value, bool):
    return [("v", "true" if value else "false")]
  return [("v", str(value))]


def _string(body):
  parts = REF.split(body)
  return [("r" if i % 2 else "s", part) for i, part in enumerate(parts) if part]


def _width(tokens):
  return sum(len(text) for _, text in tokens)


def _columns(keyed, used):
  """The shared keys of two or more one-line records and each one's width, or
  None if these are not records or lining them up would run too wide."""
  values = [v for _, v in keyed]
  if len(values) < 2 or not all(isinstance(v, dict) and v for v in values):
    return None
  if any(isinstance(x, dict | list) for v in values for x in v.values()):
    return None
  keys = list(dict.fromkeys(k for v in values for k in v))
  if len(keys) == sum(len(v) for v in values):
    return None
  columns = {k: max(_width(_cell(k, v[k])) for v in values if k in v) + 2 for k in keys}
  if any(used + _width(_record(v, columns)) > WIDE for v in values):
    return None
  return columns


def _cell(key, value):
  return [("k", _key(key)), ("p", " = "), *_inline(value)]


def _record(value, columns):
  """An inline table with each key in its column; a key it lacks leaves a gap."""
  last = max(i for i, k in enumerate(columns) if k in value)
  out = [("p", "{ ")]
  for i, (key, width) in enumerate(columns.items()):
    if i > last:
      break
    cell = _cell(key, value[key]) if key in value else []
    cell += [("p", ",")] * (key in value and i < last)
    out += [*cell, ("", " " * (width - _width(cell)) if i < last else "")]
  return [*out, ("p", " }")]
