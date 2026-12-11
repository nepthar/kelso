import argparse

from kelso.cli.system.init import DEFAULT_ROOT
from kelso.lib import service
from kelso.lib.config import load_config

UNINSTALL = """\
To remove kelso from this machine completely, run these. Nothing has been
removed yet.

  kelso down
  sudo systemctl disable --now {unit}
  sudo rm {unit_path}
  sudo rm -rf {root}
  uv tool uninstall kelso

`kelso down` stops every app but kelso-ui, which stops with kelsod in the
second command. The fourth command deletes all of kelso's data:
every app's volumes and config, the recovery phrase, and the backups in
{root}/backups unless that is a link to another disk. `sudo`, because
containers write volume files as root. A backup you keep can only be read with
the recovery phrase: `kelso secret recovery-phrase` shows it, so save it first.

Docker, uv and the images docker pulled stay; `docker image prune -a` removes
the images."""


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "uninstall",
    help="Print the commands that remove kelso from this machine completely; "
    "removes nothing itself",
  )
  parser.set_defaults(func=run, needs_config=False)


def run(_args: argparse.Namespace, _ctx) -> None:
  config = load_config()
  root = config.kelso_root if config else DEFAULT_ROOT.expanduser()
  print(
    UNINSTALL.format(unit=service.UNIT_NAME, unit_path=service.UNIT_PATH, root=root)
  )
