import subprocess
import sys

SSH = ["ssh", "-o", "BatchMode=yes"]


def remote(host: str, command: str, *, tty: bool = False) -> list[str]:
  # sshd's shell runs no profile, so the PATH lacks ~/.local/bin, where kelso's
  # own install (`uv tool install`) puts it.
  return [*SSH, *(["-t"] if tty else []), host, f"PATH=~/.local/bin:$PATH; {command}"]


def run_remote(host: str, command: str) -> None:
  done = subprocess.run(remote(host, command, tty=sys.stdin.isatty()))
  if done.returncode:
    raise SystemExit(done.returncode)
