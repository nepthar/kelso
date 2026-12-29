import argparse
import shutil
import subprocess

import kelso
from kelso.cli.action import cli_action
from kelso.cli.confirm import confirm
from kelso.cli.system.service import NO_SYSTEMD, install_service
from kelso.lib import release, service, staples
from kelso.lib.kelso import KelsoCtx

FLAG = "--human-yes"


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "update",
    help="Install the newest kelso, with its own apps, and restart kelsod",
    description="Installs the newest commit of the branch this kelso was "
    "installed from: `latest` for releases, `main` for every change. A kelso "
    "installed from a release tag stays on it. The `staples` repo's folder is replaced with the new "
    "kelso's own apps. Then kelsod restarts: apps keep running, except those "
    "in run_group always. Loaded apps stay as they are until "
    "`kelso update <app>`.",
  )
  parser.add_argument(FLAG, action="store_true", help="Do not ask first")
  parser.add_argument("--post", action="store_true", help=argparse.SUPPRESS)
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.post:
    with cli_action(ctx, "system-update"):
      return _post(ctx)
  if kelso.INSTALLED_FROM is None or kelso.INSTALLED_REF is None:
    raise ValueError(
      "This kelso was not installed from a tag or branch of a git repository, "
      "so there is nothing for it to follow. Install the one you want:\n"
      '  uv tool install --force "git+https://github.com/nepthar/kelso@latest"\n'
      "  kelso system update --post"
    )
  uv = shutil.which("uv")
  if uv is None:
    raise RuntimeError("uv is not on PATH, and kelso is installed with it.")

  if release.pinned():
    print(
      f"kelso {kelso.VERSION} is pinned to {kelso.INSTALLED_REF}. To follow "
      f"releases instead:\n"
      f'  uv tool install --force "git+{kelso.INSTALLED_FROM}@latest"\n'
      f"  kelso system update --post"
    )
    return
  update = release.find_update()
  if update is None:
    print(f"kelso {kelso.VERSION} is the newest.")
    return
  question = f"Update kelso {kelso.VERSION} to {update.ref} ({update.commit[:7]})?"
  if not args.human_yes and not confirm(question, flag=FLAG):
    print("Nothing updated.")
    return

  # Its output is the terminal's. From here this process is the old kelso, with
  # the new one's files under it, so the new one does the rest.
  source = f"git+{kelso.INSTALLED_FROM}@{update.ref}"
  if subprocess.run([uv, "tool", "install", "--force", source]).returncode:
    raise RuntimeError("uv could not install it; see its output above.")
  kelso_bin = str(service.kelsod_path().with_name("kelso"))
  post = [kelso_bin, "system", "update", "--post"]
  failed = subprocess.run(post).returncode
  if failed:
    raise RuntimeError(
      f"kelso {update.ref} is installed, but it did not finish taking over. "
      "Fix what it reported above, then run `kelso system update --post`."
    )


def _post(ctx: KelsoCtx) -> None:
  print(f"Now on kelso {kelso.VERSION}.")
  with ctx.kelso_lock("system-update"):
    folder = staples.refresh(ctx.config)
  if folder:
    print(f"Copied its apps to {folder}.")
  if service.has_systemd():
    install_service(ctx.config.kelso_root)
  else:
    print(NO_SYSTEMD)
