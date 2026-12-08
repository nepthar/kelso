"""Signing a visitor in to an app as one of its accounts, from its `[sign_in]`.

Kelso works out what a sign-in takes; a gateway app decides who gets one.
"""

import json
import re
import subprocess
from dataclasses import dataclass
from typing import Any

from kelso.lib.apps import AppID
from kelso.lib.gateways import PROVIDERS
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import SignInEntry
from kelso.lib.run_layout import loaded_routes
from kelso.lib.spec import AppSpec
from kelso.lib.util import EnvTemplate


@dataclass(frozen=True)
class HeaderSignIn:
  """The `header` level: a gateway sends `headers` on every request."""

  headers: dict[str, str]
  # The headers whose value holds a secret, for whoever prints them.
  secret_headers: frozenset[str]
  # Where the browser goes first, if the app reads its sign-in on one page.
  entry_path: str | None


@dataclass(frozen=True)
class NoSignIn:
  """The app cannot be signed in to, whatever the account."""

  reason: str


# One variant per `[sign_in]` level, plus the refusal.
SignIn = HeaderSignIn | NoSignIn


def sign_in(spec: AppSpec, account: str, ctx: KelsoCtx) -> SignIn:
  """What signs a visitor in to `spec`'s app as `account`, secrets included.

  Raises ValueError for an account the app does not have or a config left unset.
  """
  entry = spec.sign_in
  if entry is None:
    return NoSignIn(f"{spec.app}'s manifest has no [sign_in] section")
  _check_account(spec, entry, account)
  values = _config_values(spec, entry, ctx)
  headers = {entry.user_header: account}
  secret: set[str] = set()
  for header, template in entry.headers.items():
    parsed = EnvTemplate(template)
    headers[header] = parsed.substitute(values)
    if any(spec.config[ref].secret for ref in parsed.get_identifiers()):
      secret.add(header)
  return HeaderSignIn(headers, frozenset(secret), entry.entry_path)


def on_sign_in_gateway(spec: AppSpec, ctx: KelsoCtx) -> bool:
  """Whether the app has a route on a gateway provider that signs visitors in."""
  providers = ctx.config.gateway_providers
  return any(
    tag in providers
    and (cls := PROVIDERS.get(providers[tag].kind)) is not None
    and cls.SUPPORTS_SIGN_IN
    for route in loaded_routes(spec.app, ctx).values()
    for tag in route.providers
  )


def _check_account(spec: AppSpec, entry: SignInEntry, account: str) -> None:
  if not isinstance(account, str) or not account or "\r" in account or "\n" in account:
    raise ValueError(f"{spec.app}: app account cannot be empty or contain newlines")
  if entry.accounts and account not in entry.accounts:
    raise ValueError(
      f"{spec.app} has no app account {account!r}; its manifest lists "
      + ", ".join(entry.accounts)
    )


def _config_values(spec: AppSpec, entry: SignInEntry, ctx: KelsoCtx) -> dict[str, str]:
  store = ctx.app_store(spec.app)
  values: dict[str, str] = {}
  for name in entry.config_refs:
    config = spec.config[name]
    is_secret, value = store.get_config(name)
    if value is None:
      value = config.default if config.has_default() else None
    elif is_secret != config.secret:
      value = None
    if not value:
      raise ValueError(
        f"{spec.app}: [sign_in] headers needs config {name}, which is unset. "
        f"Set it with `kelso config {spec.app} {name}="
        f"{'-' if config.secret else '<value>'}`"
      )
    values[name] = value
  return values


_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}")
_USER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# sshd's shell runs no profile, so the PATH lacks ~/.local/bin; see cli/remote.py.
_ANSWER_COMMAND = "PATH=~/.local/bin:$PATH; kelso sign-in answer"


@dataclass(frozen=True)
class HostAddress:
  """Another kelso host, as ssh reaches it. Raises ValueError for a bad name."""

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
  """This host's answer to one sign-in request. Raises ValueError for a bad one."""
  if "host" in request:
    raise ValueError(
      "This request names a host, and kelso here only answers for itself"
    )
  do = request.get("do")
  if do == "apps":
    return {"apps": _sign_in_apps(ctx)}
  if do == "start":
    return _start(request, ctx)
  if do == "end":
    _asked_app(request, ctx)
    return {}
  raise ValueError(f"kelso does not know the request {do!r}")


def _asked_app(request: dict[str, Any], ctx: KelsoCtx) -> AppSpec:
  session_id = request.get("session_id")
  if session_id is not None and not (
    isinstance(session_id, str) and _SESSION_ID.fullmatch(session_id)
  ):
    raise ValueError("session_id is up to 64 letters, digits, - or _")
  app = request.get("app")
  spec = ctx.loaded_spec(AppID(app)) if isinstance(app, str) else None
  if spec is None:
    raise ValueError(f"No loaded app {app!r}")
  return spec


def _start(request: dict[str, Any], ctx: KelsoCtx) -> dict[str, Any]:
  spec = _asked_app(request, ctx)
  if not on_sign_in_gateway(spec, ctx):
    return {
      "refused": f"{spec.app} has no route on a gateway provider that signs visitors in"
    }
  account = request.get("account")
  if account is None:
    return {}
  if spec.sign_in is None:
    return {"refused": f"{spec.app}'s manifest has no [sign_in] section"}
  try:
    _check_account(spec, spec.sign_in, account)
  except ValueError as e:
    return {"refused": str(e)}
  found = sign_in(spec, account, ctx)
  assert isinstance(found, HeaderSignIn)
  if "headers" not in request.get("accepts", ()):
    raise ValueError(
      f"{spec.app} is signed in to with headers, which this request does not accept"
    )
  result: dict[str, Any] = {"headers": found.headers}
  if found.entry_path:
    result["entry_path"] = found.entry_path
  return result


def ask_host(
  address: HostAddress, request: dict[str, Any], timeout: float = 15.0
) -> dict[str, Any]:
  """Another host's answer to one sign-in request. Raises RuntimeError without one."""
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


def _sign_in_apps(ctx: KelsoCtx) -> list[str]:
  run_root = ctx.config.run_root
  apps = []
  for name in sorted(p.name for p in run_root.iterdir()) if run_root.is_dir() else ():
    try:
      spec = ctx.loaded_spec(name)
    except ValueError:
      continue
    if spec is not None and on_sign_in_gateway(spec, ctx):
      apps.append(name)
  return apps
