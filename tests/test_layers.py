import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

import kelso


def imports(text, package):
  for node in ast.walk(ast.parse(text)):
    if isinstance(node, ast.Import):
      yield from (a.name for a in node.names)
    if isinstance(node, ast.ImportFrom):
      module = resolve_name("." * node.level + (node.module or ""), package)
      for alias in node.names:
        yield f"{module}.{alias.name}"


@pytest.mark.parametrize(
  ("source", "allowed"),
  [
    ("lib", {"lib"}),
    ("operations", {"lib", "operations"}),
    ("action.py", {"lib"}),
    ("cron.py", {"lib", "operations", "action"}),
  ],
)
def test_dependencies_point_inwards(source, allowed):
  package_root = Path(kelso.__file__).parent
  root = package_root / source
  for path in [root] if root.is_file() else root.rglob("*.py"):
    package = ".".join(path.parent.relative_to(package_root.parent).parts)
    for name in imports(path.read_text(), package):
      top, _, part = name.partition(".")
      if top == "kelso" and part and not part.isupper():
        assert part.split(".")[0] in allowed, f"{path} imports {name}"


def test_relative_dependencies():
  text = "from ..daemon import sign_in\nfrom .. import action\n"
  assert list(imports(text, "kelso.operations")) == [
    "kelso.daemon.sign_in",
    "kelso.action",
  ]
