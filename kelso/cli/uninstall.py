"""`kelso init --uninstall`: say how to take kelso off this machine. It removes nothing."""

from pathlib import Path

from kelso.lib import service
from kelso.lib.config import load_config

STEPS = """\
To remove kelso from this machine completely, run these. Nothing has been
removed yet.

  kelso down
  sudo systemctl disable --now {unit}
  sudo rm {unit_path}
  sudo rm -rf {root}
  uv tool uninstall kelso

`kelso down` stops every app. The fourth command deletes all of kelso's data:
every app's volumes and config, the recovery phrase, and the backups in
{root}/backups unless that is a link to another disk. `sudo`, because
containers write volume files as root. A backup you keep can only be read with
the recovery phrase: `kelso secret recovery-phrase` shows it, so save it first.

Docker, uv and the images docker pulled stay; `docker image prune -a` removes
the images."""


def run(default_root: Path) -> None:
  config = load_config()
  root = config.kelso_root if config else default_root.expanduser()
  print(STEPS.format(unit=service.UNIT_NAME, unit_path=service.UNIT_PATH, root=root))
