import importlib.util
from pathlib import Path

SYNC = Path(__file__).parent.parent / "shared-ui" / "sync.py"


def test_both_bundles_hold_the_shared_ui_files():
  spec = importlib.util.spec_from_file_location("shared_ui_sync", SYNC)
  sync = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(sync)
  assert sync.stale() == [], "run shared-ui/sync.py"
