import argparse
from pathlib import Path

from kelso.cli.action import cli_action
from kelso.lib import service
from kelso.lib.kelso import KelsoCtx

NO_SYSTEMD = (
  "This machine does not run systemd, so kelsod was not installed as a service. "
  "Run `kelsod` in a terminal if you need the admin socket and daemon."
)


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "service",
    help="Write kelsod's systemd unit with sudo, then start it now and at boot",
  )
  parser.set_defaults(func=_install)


def install_service(root: Path) -> None:
  if not service.has_systemd():
    raise RuntimeError(NO_SYSTEMD)
  unit = service.write_unit(root)
  print(f"Wrote {unit}")
  service.activate()
  if not service.stays_up():
    raise RuntimeError(
      f"kelsod started but did not stay running. See why with "
      f"`journalctl -u {service.UNIT_NAME}`, fix it, then run "
      f"`kelso system service` again."
    )
  print(f"kelsod is running as {service.UNIT_NAME}, and will start at boot.")
  print(f"  Logs: journalctl -u {service.UNIT_NAME}")


def _install(_args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with cli_action(ctx, "service"):
    install_service(ctx.config.kelso_root)
