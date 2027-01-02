"""kelsod as a systemd system service that runs as the person who installed it.
Not a user service: that manager keeps the groups it started with, so kelsod
could not reach docker until a reboot after joining the `docker` group.
"""

import getpass
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

UNIT_NAME = "kelsod.service"
UNIT_PATH = Path("/etc/systemd/system") / UNIT_NAME

UNIT_TEMPLATE = """\
[Unit]
Description=Kelso admin daemon
After=docker.service
# Docker stops every container when it stops. PartOf takes kelsod down with
# it, and docker.service under WantedBy starts it again, so the apps come
# back the way they do at boot. A package upgrade stops and starts Docker.
PartOf=docker.service

[Service]
Type=simple
User={user}
ExecStart="{kelsod}"
Environment="KELSO_ROOT={root}"
Restart=on-failure

[Install]
WantedBy=multi-user.target docker.service
"""

ACTIVATE = (
  ("sudo", "systemctl", "daemon-reload"),
  ("sudo", "systemctl", "enable", UNIT_NAME),
  # restart, not start: rerunning after an upgrade has to pick up the new code.
  ("sudo", "systemctl", "restart", UNIT_NAME),
)


def has_systemd() -> bool:
  return Path("/run/systemd/system").is_dir() and shutil.which("systemctl") is not None


def kelsod_path() -> Path:
  sibling = Path(sys.executable).parent / "kelsod"
  if sibling.is_file():
    return sibling
  found = shutil.which("kelsod")
  if found:
    return Path(found)
  raise RuntimeError(
    f"kelsod is not installed next to kelso ({sibling}) or on PATH; "
    f"reinstall kelso with `uv tool install`"
  )


def _unit_root(text: str) -> str | None:
  prefix = 'Environment="KELSO_ROOT='
  for line in text.splitlines():
    if line.startswith(prefix):
      return line.removeprefix(prefix).removesuffix('"')
  return None


def write_unit(root: Path) -> Path:
  if UNIT_PATH.is_file():
    serves = _unit_root(UNIT_PATH.read_text())
    if serves is not None and serves != str(root):
      raise RuntimeError(
        f"{UNIT_PATH} already runs kelsod for {serves}. Remove it first if this "
        f"machine's kelsod should serve {root} instead."
      )
  text = UNIT_TEMPLATE.format(user=getpass.getuser(), kelsod=kelsod_path(), root=root)
  with tempfile.NamedTemporaryFile("w", suffix=".service") as unit:
    unit.write(text)
    unit.flush()
    command = ("sudo", "install", "-m", "644", unit.name, str(UNIT_PATH))
    error = _sudo(command)
  if error is not None:
    raise RuntimeError(
      f"Could not write {UNIT_PATH}: {error}\n"
      f"kelsod runs as a system service, which takes sudo to install. Run "
      f"`kelso system service` from a terminal where sudo can ask for your "
      f"password."
    )
  return UNIT_PATH


def stays_up(settle: float = 2.0) -> bool:
  time.sleep(settle)
  result = subprocess.run(
    ("systemctl", "is-active", UNIT_NAME), capture_output=True, text=True
  )
  return result.stdout.strip() == "active"


def _sudo(command: tuple[str, ...]) -> str | None:
  # stdout and stdin stay the terminal's, so sudo can ask for a password.
  try:
    result = subprocess.run(command, stderr=subprocess.PIPE, text=True)
  except OSError as e:
    return str(e)
  return (result.stderr.strip() or "failed") if result.returncode else None


def activate() -> None:
  for i, command in enumerate(ACTIVATE):
    error = _sudo(command)
    if error is not None:
      left = "\n".join(f"  {' '.join(c)}" for c in ACTIVATE[i:])
      raise RuntimeError(
        f"`{' '.join(command)}` failed: {error}\n"
        f"The unit is written; finish with:\n{left}"
      )
