import json
import re
import subprocess
from dataclasses import dataclass
from typing import Any

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.sign_in import COMMAND_SECONDS
from kelso.operations import sign_in

_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
_USER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")
_APP_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# sshd's shell runs no profile, so the PATH lacks ~/.local/bin; see cli/remote.py.
_ANSWER_COMMAND = "PATH=~/.local/bin:$PATH; kelso sign-in answer"


@dataclass(frozen=True)
class HostAddress:
  host: str
  user: str | None = None

  def __post_init__(self) -> None:
    if not isinstance(self.host, str) or not _HOST.fullmatch(self.host):
      raise ValueError(f"{self.host!r} is not a valid host name")
    if self.user is not None and (
      not isinstance(self.user, str) or not _USER.fullmatch(self.user)
    ):
      raise ValueError(f"{self.user!r} is not a valid user name")

  def __str__(self) -> str:
    return f"{self.user}@{self.host}" if self.user else self.host


def answer(request: dict[str, Any], ctx: KelsoCtx) -> dict[str, Any]:
  if "host" in request:
    raise ValueError(
      "This request names a host, and kelso here only answers for itself"
    )
  do = request.get("do")
  if do == "apps":
    return {"apps": sign_in.apps(ctx)}
  if do not in ("accounts", "start", "end"):
    raise ValueError(f"kelso does not know the request {do!r}")
  app, session_id = _target(request)
  route = _route(request)
  try:
    if do == "accounts":
      return {"accounts": sign_in.accounts(ctx, app, route)}
    if do == "end":
      return sign_in.end(ctx, app, route, session_id)
    account = request.get("app_account")
    if account is not None and not isinstance(account, str):
      raise sign_in.SignInRefused(f"{app}: app account must be a string")
    return sign_in.start(
      ctx,
      app,
      route,
      app_account=account,
      session_id=session_id,
      accepts=_accepts(request),
      origin=_origin(request),
    )
  except sign_in.SignInRefused as e:
    return {"refused": str(e)}


def _accepts(request: dict[str, Any]) -> list[str]:
  raw = request.get("accepts", [])
  if not isinstance(raw, list) or not all(isinstance(part, str) for part in raw):
    raise ValueError("accepts must be a list of part names")
  return raw


def _route(request: dict[str, Any]) -> str:
  route = request.get("route")
  if not isinstance(route, str):
    raise ValueError("A sign-in request names the app's route")
  return route


def _origin(request: dict[str, Any]) -> str | None:
  origin = request.get("origin")
  if origin is None:
    return None
  if (
    not isinstance(origin, str)
    or not origin.startswith(("https://", "http://"))
    or any(c in origin for c in ("\r", "\n", " "))
  ):
    raise ValueError("origin must be an http:// or https:// origin")
  return origin


def _target(request: dict[str, Any]) -> tuple[AppID, str | None]:
  app_session_id = request.get("app_session_id")
  if app_session_id is not None and not (
    isinstance(app_session_id, str) and _APP_SESSION_ID.fullmatch(app_session_id)
  ):
    raise ValueError("app_session_id is up to 64 letters, digits, - or _")
  app = request.get("app")
  if not isinstance(app, str):
    raise ValueError("A sign-in request names the app")
  return AppID(app), app_session_id


def ask_host(address: HostAddress, request: dict[str, Any]) -> dict[str, Any]:
  timeout = COMMAND_SECONDS + 10
  command = [
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "StrictHostKeyChecking=accept-new",
    "--",
    str(address),
    _ANSWER_COMMAND,
  ]
  try:
    result = subprocess.run(
      command,
      input=json.dumps(request),
      capture_output=True,
      text=True,
      timeout=timeout,
    )
  except FileNotFoundError:
    raise RuntimeError("ssh is not installed on this host") from None
  except subprocess.TimeoutExpired:
    raise RuntimeError(f"{address} did not answer in {timeout:g} seconds") from None
  # 255 is ssh's own failure; any other status is the far command's.
  if result.returncode == 255:
    raise RuntimeError(_ssh_failure(address, result.stderr))
  try:
    answered = json.loads(result.stdout)
  except ValueError:
    answered = None
  if not isinstance(answered, dict):
    if result.returncode == 127:
      raise RuntimeError(
        f"kelso is not installed on {address.host}, or ssh cannot find it"
      )
    # argparse's status for a command it does not have.
    if result.returncode == 2:
      raise RuntimeError(
        f"The kelso on {address.host} is too old to answer sign-in requests; "
        f"update it there"
      )
    said = (result.stderr or result.stdout).strip().splitlines()
    raise RuntimeError(
      f"{address} did not answer as kelso does" + (f": {said[-1]}" if said else "")
    )
  if "error" in answered:
    raise RuntimeError(f"{address}: {answered['error']}")
  return answered


def _ssh_failure(address: HostAddress, stderr: str) -> str:
  host = address.host
  if "Could not resolve hostname" in stderr:
    return f"Could not find the host {host}"
  if "Connection refused" in stderr:
    return f"{host} refused the connection; is ssh running there?"
  if "timed out" in stderr:
    return f"Could not connect to {host}: it did not answer"
  if "Permission denied" in stderr:
    who = address.user or "the user kelsod runs as"
    return (
      f"Could not connect to {host}: it did not accept this host's ssh key for {who}"
    )
  if "HOST IDENTIFICATION HAS CHANGED" in stderr or "Host key verification" in stderr:
    return (
      f"{host} is not the host kelso reached under that name before. If it was "
      f"reinstalled, run `ssh-keygen -R {host}` as the user kelsod runs as"
    )
  said = stderr.strip().splitlines()
  return f"Could not connect to {host}" + (f": {said[-1]}" if said else "")
