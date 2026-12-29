import ast
from pathlib import Path

import pytest

import kelso


def imports(path):
  for node in ast.walk(ast.parse(path.read_text())):
    if isinstance(node, ast.Import):
      yield from (a.name for a in node.names)
    if isinstance(node, ast.ImportFrom):
      for alias in node.names:
        yield f"{node.module}.{alias.name}"


@pytest.mark.parametrize(
  ("source", "allowed"),
  [
    ("lib", {"lib"}),
    ("operations", {"lib", "operations"}),
    ("action.py", {"lib"}),
  ],
)
def test_dependencies_point_inwards(source, allowed):
  root = Path(kelso.__file__).parent / source
  for path in [root] if root.is_file() else root.rglob("*.py"):
    for name in imports(path):
      package, _, part = name.partition(".")
      if package == "kelso" and part and not part.isupper():
        assert part.split(".")[0] in allowed, f"{path} imports {name}"
