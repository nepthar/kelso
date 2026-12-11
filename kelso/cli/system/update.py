import argparse
import shutil
import subprocess

import kelso
from kelso.cli.confirm import confirm
from kelso.cli.system.service import NO_SYSTEMD, install_service
from kelso.lib import git, service
from kelso.lib.kelso import KelsoCtx
from kelso.lib.update_check import KELSO

FLAG = "--human-yes"


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "update",
    help="Install the newest kelso from where this one came from, and restart "
    "kelsod on it",
    description="Installs kelso again from the repository and the tag or branch "
    "it was installed from, when that has moved, then restarts kelsod. Apps "
    "keep running, except those in start group 0, which restart with kelsod. "
    "Repos and loaded apps stay as they are: `kelso doctor` says which repos "
    "have changed.",
  )
  parser.add_argument(FLAG, action="store_true", help="Do not ask first")
  parser.add_argument("--post", action="store_true", help=argparse.SUPPRESS)
  parser.set_defaults(
    func=run, activity=lambda args: "system-update" if args.post else None
  )


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.post:
    return _post(ctx)
  url, ref = kelso.INSTALLED_FROM, kelso.INSTALLED_REF
  if url is None or ref is None:
    raise ValueError(
      "This kelso was not installed from a tag or branch of a git repository, "
      "so there is nothing for it to follow. Install the one you want:\n"
      '  uv tool install --force "git+https://github.com/nepthar/kelso@latest"\n'
      "  kelso system update --post"
    )
  uv = shutil.which("uv")
  if uv is None:
    raise RuntimeError("uv is not on PATH, and kelso is installed with it.")

  newest = git.remote_sha(url, ref)
  if newest is None:
    raise RuntimeError(f"{url} has no tag or branch named {ref}.")
  if newest == kelso.INSTALLED_COMMIT:
    print(f"kelso {kelso.VERSION} is the newest at {ref}.")
    return
  question = f"Update kelso {kelso.VERSION} to {ref} ({newest[:7]})?"
  if not args.human_yes and not confirm(question, flag=FLAG):
    print("Nothing updated.")
    return

  # Its output is the terminal's. From here this process is the old kelso, with
  # the new one's files under it, so the new one does the rest.
  if subprocess.run([uv, "tool", "install", "--force", f"git+{url}@{ref}"]).returncode:
    raise RuntimeError("uv could not install it; see its output above.")
  kelso_bin = service.kelsod_path().with_name("kelso")
  failed = subprocess.run([str(kelso_bin), "system", "update", "--post"]).returncode
  if failed:
    raise SystemExit(failed)


def _post(ctx: KelsoCtx) -> None:
  """What a newly installed kelso does to take over from the one before it."""
  print(f"Now on kelso {kelso.VERSION}.")
  if kelso.INSTALLED_COMMIT:
    with ctx.kelso_lock("system-update"):
      ctx.kelso_db.set_upstream(KELSO, kelso.INSTALLED_COMMIT)
  if service.has_systemd():
    install_service(ctx.config.kelso_root)
  else:
    print(NO_SYSTEMD)
