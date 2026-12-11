import argparse
import dataclasses
import shutil
import subprocess

import kelso
from kelso.cli.confirm import confirm
from kelso.cli.system.service import NO_SYSTEMD, install_service
from kelso.lib import release, service
from kelso.lib import repo as repo_lib
from kelso.lib.config import load_config_file
from kelso.lib.config_edit import set_repo_url
from kelso.lib.kelso import KelsoCtx

FLAG = "--human-yes"


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "update",
    help="Install the newest kelso, move its own apps' repo to match, and "
    "restart kelsod",
    description="Installs the release the `latest` tag names, when that is "
    "newer than this kelso, or the newest commit of the branch this kelso was "
    "installed from. A repo of kelso's own apps that sits at this kelso's tag "
    "moves to the new one with it. Then kelsod restarts: apps keep running, "
    "except those in start group 0. Loaded apps stay as they are until "
    "`kelso update <app>`.",
  )
  parser.add_argument(FLAG, action="store_true", help="Do not ask first")
  parser.add_argument("--post", nargs="?", const="", help=argparse.SUPPRESS)
  parser.set_defaults(
    func=run,
    activity=lambda args: None if args.post is None else "system-update",
  )


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.post is not None:
    return _post(ctx, args.post)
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

  update = release.find_update()
  if update is None:
    print(f"kelso {kelso.VERSION} is the newest.")
    return
  question = f"Update kelso {kelso.VERSION} to {update.new} ({update.commit[:7]})?"
  if not args.human_yes and not confirm(question, flag=FLAG):
    print("Nothing updated.")
    return

  # Its output is the terminal's. From here this process is the old kelso, with
  # the new one's files under it, so the new one does the rest.
  source = f"git+{kelso.INSTALLED_FROM}@{update.new}"
  if subprocess.run([uv, "tool", "install", "--force", source]).returncode:
    raise RuntimeError("uv could not install it; see its output above.")
  kelso_bin = str(service.kelsod_path().with_name("kelso"))
  post = [kelso_bin, "system", "update", "--post", update.old]
  failed = subprocess.run(post).returncode
  if failed:
    raise RuntimeError(
      f"kelso {update.new} is installed, but it did not finish taking over. "
      f"Fix what it reported above, then run `{' '.join(post[1:])}`."
    )


def _same_repository(a: str, b: str) -> bool:
  return a.lower().rstrip("/").removesuffix(".git") == (
    b.lower().rstrip("/").removesuffix(".git")
  )


def _move_repos(ctx: KelsoCtx, old: str) -> None:
  """Bring each repo of kelso's own repository at `old` to this kelso's ref."""
  new = kelso.INSTALLED_REF
  moved = []
  for name, repo in ctx.config.repos.items():
    remote = repo.remote
    if remote is None or remote.ref not in (old, release.LATEST):
      continue
    if not _same_repository(remote.clone_url, kelso.INSTALLED_FROM):
      continue
    if remote.ref != new:
      set_repo_url(ctx, name, dataclasses.replace(remote, ref=new).url)
    moved.append(name)
  fresh = KelsoCtx(load_config_file(ctx.config.config_path))
  for name in moved:
    for result in repo_lib.update(fresh, name):
      print(f"Repo {name} is at {new} ({result.sha[:8]}).")


def _post(ctx: KelsoCtx, old: str) -> None:
  """What a newly installed kelso does to take over from the one before it."""
  print(f"Now on kelso {kelso.VERSION}.")
  if old and kelso.INSTALLED_FROM and kelso.INSTALLED_REF:
    _move_repos(ctx, old)
  if service.has_systemd():
    install_service(ctx.config.kelso_root)
  else:
    print(NO_SYSTEMD)
