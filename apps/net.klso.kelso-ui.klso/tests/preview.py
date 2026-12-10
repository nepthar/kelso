"""Serves kelso-ui over plain http against the tests' fake kelsod, for a look.

  cd ui && uv run python ../tests/preview.py 9794

No password is asked. The theme is kept in a temporary file.
"""

import os
import sys
import tempfile
from pathlib import Path

from fakekelsod import FakeKelsod

os.environ["KELSO_API"] = FakeKelsod().start().address
os.environ["KELSO_UI_NO_AUTH"] = "1"
os.environ["KELSO_UI_ID"] = "preview"
os.environ["KELSO_UI_SETTINGS"] = str(Path(tempfile.mkdtemp()) / "settings.json")
sys.path.insert(0, str(Path(__file__).parent.parent / "ui"))

import uvicorn  # noqa: E402

uvicorn.run("server:app", port=int(sys.argv[1]))
