"""`kelso deploy`, and running kelso on another host over ssh."""

import json
import logging
import shlex
import subprocess
import sys
from pathlib import Path

from kelso.cli.apps import review
from kelso.cli.base import DANGER, Refused, arg, command, flag
from kelso.lib.bundle import KLSO_MD_SUFFIX, KLSO_SUFFIX, app_id_from_path, load_bundle
from kelso.lib.config import REPOS_DIR
from kelso.lib.configflow import ConfigRequest, request_from_view
from kelso.lib.kelso import KelsoCtx
from kelso.lib.repo import LOCAL_REPO
from kelso.lib.spec import AppSpec

logger = logging.getLogger("kelso.cli")

SSH = ["ssh", "-o", "BatchMode=yes"]


def remote(host: str, command: str, *, tty: bool = False) -> list[str]:
  # sshd's shell runs no profile, so the PATH lacks ~/.local/bin, where kelso's
  # own install (`uv tool install`) puts it.
  return [*SSH, *(["-t"] if tty else []), host, f"PATH=~/.local/bin:$PATH; {command}"]


def _ask(host: str, command: str) -> subprocess.CompletedProcess:
  return subprocess.run(remote(host, command), capture_output=True, text=True)


def remote_request(host: str, app: str) -> ConfigRequest:
  asked = _ask(host, f"kelso config {app} --json")
  if asked.returncode:
    raise ValueError(f"Could not ask {host} what {app} needs: {asked.stderr.strip()}")
  return request_from_view(json.loads(asked.stdout))


def run_remote(host: str, command: str) -> None:
  _check(subprocess.run(remote(host, command, tty=sys.stdin.isatty())))


def _check(done: subprocess.CompletedProcess) -> None:
  if done.returncode:
    raise SystemExit(done.returncode)


@command(
  "deploy",
  "Copy an app bundle to another host and load or update it there",
  arg(
    "bundle",
    metavar="PATH",
    help=f"Path to a {KLSO_SUFFIX} folder or {KLSO_MD_SUFFIX} file",
  ),
  arg("host", metavar="HOST", help="A host you can `ssh` to"),
  flag(
    "--no-backup",
    help="Update without backing up first, when the host's backup disk is not there",
  ),
  DANGER,
)
def deploy(args, ctx: KelsoCtx) -> None:
  source = Path(args.bundle).expanduser().resolve()
  app, host = app_id_from_path(source), args.host
  spec = load_bundle(source).app_spec()
  files = _files(source, spec)
  if not review(spec, None, accept_danger=args.accept_danger):
    print("Nothing deployed.")
    return

  found = _ask(host, "kelso root")
  if found.returncode:
    raise Refused(
      f"Could not run kelso on {host}: {found.stderr.strip()}\n"
      f"Nothing was copied. Check that `ssh {host} '~/.local/bin/kelso root'` works."
    )
  dest = f"{found.stdout.strip()}/{REPOS_DIR}/{LOCAL_REPO}/{source.name}"

  asked = _ask(host, f"kelso status {app} --json")
  if asked.returncode not in (0, 1):
    raise Refused(f"Could not ask {host} about {app}: {asked.stderr.strip()}")
  there = json.loads(asked.stdout) if asked.returncode == 0 else {}
  was = there.get("bundle") if there.get("loaded") else None
  if not was:
    command = f"kelso start {app}@{LOCAL_REPO} --accept-danger --wait"
  elif was == dest:
    command = f"kelso update {app} --accept-danger --start"
    command += " --no-backup" if args.no_backup else ""
  else:
    raise Refused(
      f"{host} already has {app} loaded from {was}. Nothing was copied.\n"
      f"If this is the same app and you want to deploy your version, remove it "
      f"on {host} first with `kelso rm --purge {app}`, which deletes its data "
      f"and config.\n"
      f"If this is a different app, give yours another app id."
    )

  logger.info(f"Copying {source.name} to {host}:{dest}")
  rsync = ["rsync", "-a", "--delete", "-e", shlex.join(SSH)]
  if source.is_dir():
    copy = subprocess.run([*rsync, "--relative", *files, f"{host}:{dest}/"], cwd=source)
  else:
    copy = subprocess.run([*rsync, str(source), f"{host}:{dest}"])
  _check(copy)

  request = remote_request(host, app)
  if missing := request.missing():
    if not sys.stdin.isatty():
      raise ValueError(_needs(host, app, request, missing))
    run_remote(host, f"kelso config {app} --edit")
  _check(subprocess.run(remote(host, command)))


def _needs(host: str, app: str, request: ConfigRequest, missing: list[str]) -> str:
  lines = [f"{app} was copied to {host} but not started. It needs:"]
  for name in missing:
    entry = request.field(name)
    assert entry is not None
    one_of = f" One of: {', '.join(entry.choices)}." if entry.choices else ""
    secret = " (secret)" if entry.secret else ""
    lines.append(f"  {name}{secret}: {entry.desc}{one_of}")
  lines.append(
    f"Set each with `kelso config {app} NAME=VALUE --host {host}` (NAME=- for a "
    f"secret), or fill them in with `kelso config {app} --edit --host {host}`; "
    f"then deploy again."
  )
  return "\n".join(lines)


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
    files.append(src)
  return files
