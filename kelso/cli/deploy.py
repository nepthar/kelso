import argparse
import json
import logging
import re
import shlex
import subprocess
from pathlib import Path

from kelso import VERSION
from kelso.cli.confirm import Refused
from kelso.cli.load import review
from kelso.cli.remote import SSH, remote
from kelso.lib.bundle import KLSO_MD_SUFFIX, KLSO_SUFFIX, app_id_from_path, load_bundle
from kelso.lib.config import REPOS_DIR
from kelso.lib.configflow import ConfigRequest, request_from_view
from kelso.lib.kelso import KelsoCtx
from kelso.lib.repo import LOCAL_REPO
from kelso.lib.run_layout import build_contexts
from kelso.lib.spec import AppSpec

logger = logging.getLogger("kelso.cli")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "deploy",
    help="Copy an app bundle to another host and load or update it there",
  )
  parser.add_argument(
    "bundle",
    metavar="PATH",
    help=f"Path to a {KLSO_SUFFIX} folder or {KLSO_MD_SUFFIX} file",
  )
  parser.add_argument("host", metavar="HOST", help="A host you can `ssh` to")
  parser.add_argument(
    "--no-backup",
    action="store_true",
    help="Update without backing up first, when the host's backup disk is not there",
  )
  parser.add_argument(
    "--human-yes",
    action="store_true",
    help=(
      "Load although its access card marks something DANGER; the operator "
      "should review it first"
    ),
  )
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  source = Path(args.bundle).expanduser().resolve()
  app = app_id_from_path(source)
  host = args.host
  spec = load_bundle(source).app_spec()
  files = _files(source, spec)
  if not review(spec, None, human_yes=args.human_yes):
    print("Nothing deployed.")
    return

  found = subprocess.run(
    remote(host, "kelso --version && kelso root"), capture_output=True, text=True
  )
  if found.returncode:
    raise Refused(
      f"Could not run kelso on {host}: {found.stderr.strip()}\n"
      f"Nothing was copied. Check that `ssh {host} '~/.local/bin/kelso root'` works."
    )
  theirs, root = found.stdout.strip().splitlines()
  _check_version(host, theirs.removeprefix("kelso "))
  dest = f"{root}/{REPOS_DIR}/{LOCAL_REPO}/{source.name}"

  asked = subprocess.run(
    remote(host, f"kelso status {app} --json"), capture_output=True, text=True
  )
  if asked.returncode not in (0, 1):
    raise Refused(f"Could not ask {host} about {app}: {asked.stderr.strip()}")
  there = json.loads(asked.stdout) if asked.returncode == 0 else {}
  was = there.get("bundle") if there.get("loaded") else None
  if not was:
    command = f"kelso start {app}@{LOCAL_REPO} --human-yes --wait"
  elif was == dest:
    command = f"kelso update {app} --human-yes --start"
    if args.no_backup:
      command += " --no-backup"
  else:
    raise Refused(
      f"{host} already has {app} loaded from {was}. Nothing was copied.\n"
      f"If this is the same app and you want to deploy your version, remove it "
      f"on {host} first with `kelso rm --purge {app}`, which deletes its data "
      f"and config.\n"
      f"If this is a different app, give yours another app id."
    )

  logger.info(f"Copying {source.name} to {host}:{dest}")
  rsync = ["rsync", "-a", "-e", shlex.join(SSH)]
  if source.is_dir():
    # Safe to remove: nothing on the host reads it until the load below.
    _check(subprocess.run(remote(host, f"rm -rf {shlex.quote(dest)}")))
    copy = subprocess.run([*rsync, "--relative", *files, f"{host}:{dest}/"], cwd=source)
  else:
    copy = subprocess.run([*rsync, str(source), f"{host}:{dest}"])
  _check(copy)

  _check_settings(host, app, updating=bool(was))
  _check(subprocess.run(remote(host, command)))


def _release(version: str) -> tuple[int, int]:
  found = re.match(r"(\d+)\.(\d+)", version)
  if not found:
    raise Refused(
      f"Could not read a kelso version from {version!r}. Nothing was copied."
    )
  return int(found[1]), int(found[2])


def _check_version(host: str, theirs: str) -> None:
  # Only older: a newer host refuses what it dropped, with a clear message, at load.
  if _release(theirs) < _release(VERSION):
    raise Refused(
      f"{host} runs kelso {theirs}, older than the {VERSION} here that checked "
      f"this bundle, so it may not know everything the manifest uses. Nothing "
      f"was copied.\n"
      f"Upgrade kelso on {host} to this release; `kelso agent-help upgrade` "
      f"says how."
    )


def _check_settings(host: str, app: str, *, updating: bool) -> None:
  config = f"kelso config {app}@{LOCAL_REPO}"
  request = _remote_request(host, config)
  missing = request.missing()
  if not missing:
    return

  action, past = ("update", "updated") if updating else ("start", "started")
  lines = [f"{app} was copied to {host} but not {past}. Required settings are missing:"]
  for name in missing:
    entry = request.field(name)
    assert entry is not None
    one_of = f" One of: {', '.join(entry.choices)}." if entry.choices else ""
    secret = " (secret)" if entry.secret else ""
    lines.append(f"  {name}{secret}: {entry.desc}{one_of}")
  lines.append(
    f"Set each with `{config} NAME=VALUE --host {host}` (NAME=- for a "
    f"secret), or fill them in with `{config} --edit --host {host}`."
  )
  lines.append(f"Once addressed, redeploy to {action}.")
  raise ValueError("\n".join(lines))


def _remote_request(host: str, config: str) -> ConfigRequest:
  asked = subprocess.run(
    remote(host, f"{config} --json"), capture_output=True, text=True
  )
  if asked.returncode:
    raise ValueError(f"Could not read config on {host}: {asked.stderr.strip()}")
  return request_from_view(json.loads(asked.stdout))


def _files(source: Path, spec: AppSpec) -> list[str]:
  if not source.is_dir():
    return []
  files = ["manifest.toml"]
  for name, volume in spec.volumes.items():
    if volume.kind != "app":
      continue
    src = volume.src or name
    if not (source / src).exists():
      raise Refused(
        f"[volumes.{name}] names {src}, which is not in {source}. "
        f"Nothing was copied; add it or fix the volume's src."
      )
    if src not in files:
      files.append(src)
  try:
    build_contexts(spec, source)
  except ValueError as e:
    raise Refused(f"{e}\nNothing was copied.") from e
  for unit in spec.run_units.values():
    if unit.build is not None and unit.build not in files:
      files.append(unit.build)
  return files


def _check(done: subprocess.CompletedProcess) -> None:
  if done.returncode:
    raise SystemExit(done.returncode)
