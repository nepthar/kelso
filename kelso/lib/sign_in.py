"""Signing a visitor in to an app as one of its accounts, from a route's
`[sign_in.<route>]`.

Kelso works out what a sign-in takes; a gateway app decides who gets one.
"""

import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any

from kelso.lib.app_config import resolve_value
from kelso.lib.apps import AppID
from kelso.lib.docker import DOCKER
from kelso.lib.gateways import PROVIDERS
from kelso.lib.kelso import KelsoCtx
from kelso.lib.lifecycle.run import compose_env
from kelso.lib.manifest import (
  BrowserSignIn,
  DynamicAccounts,
  FixedAccounts,
  HeaderBrowserSignIn,
  SessionBrowserSignIn,
)
from kelso.lib.run_layout import command_argv, loaded_routes
from kelso.lib.spec import AppSpec
from kelso.lib.util import EnvTemplate


@dataclass(frozen=True)
class HeaderSignIn:
  headers: dict[str, str]
  secret_headers: frozenset[str]
  entry_path: str | None


@dataclass(frozen=True)
class SessionSignIn:
  command: str


@dataclass(frozen=True)
class NoSignIn:
  reason: str


SignIn = HeaderSignIn | SessionSignIn | NoSignIn


def sign_in(spec: AppSpec, route: str, app_account: str, ctx: KelsoCtx) -> SignIn:
  browser = _route_browser(spec, route)
  if isinstance(browser, str):
    return NoSignIn(browser)
  _check_app_account(spec, browser, app_account)
  if isinstance(browser, SessionBrowserSignIn):
    return SessionSignIn(browser.command)
  values = _config_values(spec, route, browser, ctx)
  headers = {browser.user_header: app_account}
  secret: set[str] = set()
  for header, template in browser.headers:
    parsed = EnvTemplate(template)
    headers[header] = parsed.substitute(values)
    if not _fits_header(headers[header]):
      raise ValueError(
        f"{spec.app}: [sign_in.{route}] header {header} has a value no header can "
        "carry; check its config for line breaks and characters outside Latin-1"
      )
    if any(spec.config[ref].secret for ref in parsed.get_identifiers()):
      secret.add(header)
  return HeaderSignIn(headers, frozenset(secret), browser.entry_path)


def _route_browser(spec: AppSpec, route: str) -> BrowserSignIn | str:
  if route not in spec.routes:
    return f"{spec.app} has no route {route!r}"
  entry = spec.routes[route].sign_in
  if entry is None:
    return f"{spec.app}'s manifest has no [sign_in.{route}] section"
  if entry.browser is None:
    return f"{spec.app}'s [sign_in.{route}] has no kind"
  return entry.browser


def sign_in_route(spec: AppSpec) -> str:
  routes = [
    name
    for name, route in spec.routes.items()
    if route.sign_in and route.sign_in.browser is not None
  ]
  if not routes:
    raise ValueError(f"{spec.app}'s manifest has no [sign_in.<route>] with a kind")
  if len(routes) > 1:
    raise ValueError(
      f"{spec.app} signs visitors in on several routes; pick one with --route: "
      + ", ".join(routes)
    )
  return routes[0]


def on_sign_in_gateway(spec: AppSpec, ctx: KelsoCtx, route: str | None = None) -> bool:
  providers = ctx.config.gateway_providers
  return any(
    tag in providers
    and (cls := PROVIDERS.get(providers[tag].kind)) is not None
    and cls.SUPPORTS_SIGN_IN
    for name, assigned in loaded_routes(spec.app, ctx).items()
    if route in (None, name)
    for tag in assigned.providers
  )


def _check_app_account(spec: AppSpec, browser: BrowserSignIn, app_account: str) -> None:
  if (
    not isinstance(app_account, str) or not app_account or not app_account.isprintable()
  ):
    raise ValueError(
      f"{spec.app}: app account cannot be empty or contain unprintable characters"
    )
  # A gateway shows this to the visitor, so it names no other account.
  if (
    isinstance(browser.accounts, FixedAccounts)
    and app_account not in browser.accounts.names
  ):
    raise ValueError(
      f"{spec.app} has no app account {app_account!r} in its manifest's accounts"
    )
  if isinstance(browser, HeaderBrowserSignIn) and not _fits_header(app_account):
    raise ValueError(
      f"{spec.app} is told its app account in a header, which cannot carry "
      f"{app_account!r}: use Latin-1 characters only"
    )


def _fits_header(value: str) -> bool:
  try:
    value.encode("latin-1")
  except UnicodeEncodeError:
    return False
  return value.isprintable()


def _config_values(
  spec: AppSpec, route: str, browser: HeaderBrowserSignIn, ctx: KelsoCtx
) -> dict[str, str]:
  store = ctx.app_store(spec.app)
  values: dict[str, str] = {}
  for name in browser.config_refs:
    config = spec.config[name]
    value = resolve_value(spec, store, name).value
    if not value:
      raise ValueError(
        f"{spec.app}: [sign_in.{route}] headers needs config {name}, which is unset. "
        f"Set it with `kelso config {spec.app} {name}="
        f"{'-' if config.secret else '<value>'}`"
      )
    values[name] = value
  return values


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
    return {"apps": _sign_in_apps(ctx)}
  if do == "accounts":
    return _accounts(request, ctx)
  if do == "start":
    return _start(request, ctx)
  if do == "end":
    spec = _loaded_app(request, ctx)
    # Ended as far as a gateway can tell, so it stops asking.
    if spec is None:
      return {}
    route = spec.routes.get(_route(request))
    browser = route.sign_in.browser if route and route.sign_in else None
    if not isinstance(browser, SessionBrowserSignIn):
      return {}
    # Skips on_sign_in_gateway so a gateway can still end sessions after unrouting an app.
    payload = {
      "do": "end",
      "app": str(spec.app),
      "route": route.route_name,
      "app_session_id": request.get("app_session_id"),
    }
    return _run_command(spec, browser.command, payload, ctx)
  raise ValueError(f"kelso does not know the request {do!r}")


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


def _loaded_app(request: dict[str, Any], ctx: KelsoCtx) -> AppSpec | None:
  app_session_id = request.get("app_session_id")
  if app_session_id is not None and not (
    isinstance(app_session_id, str) and _APP_SESSION_ID.fullmatch(app_session_id)
  ):
    raise ValueError("app_session_id is up to 64 letters, digits, - or _")
  app = request.get("app")
  if not isinstance(app, str):
    raise ValueError("A sign-in request names the app")
  return ctx.loaded_spec(AppID(app))


def _asked_app(request: dict[str, Any], ctx: KelsoCtx) -> AppSpec:
  spec = _loaded_app(request, ctx)
  if spec is None:
    raise ValueError(f"No loaded app {request['app']!r}")
  return spec


def _not_on_gateway(spec: AppSpec, route: str, ctx: KelsoCtx) -> str | None:
  if on_sign_in_gateway(spec, ctx, route):
    return None
  return (
    f"{spec.app}'s route {route} is not on a gateway provider that signs visitors in"
  )


def _accounts(request: dict[str, Any], ctx: KelsoCtx) -> dict[str, Any]:
  spec = _asked_app(request, ctx)
  route = _route(request)
  if reason := _not_on_gateway(spec, route, ctx):
    return {"refused": reason}
  browser = _route_browser(spec, route)
  if isinstance(browser, str):
    return {"refused": browser}
  match browser.accounts:
    case FixedAccounts(names=fixed):
      return {"accounts": list(fixed)}
    case None:
      return {"accounts": []}
    case DynamicAccounts(command=cmd_name):
      stdout, _ = _exec_command(spec, cmd_name, ctx, label="accounts command")
      # Split only on LF/CRLF so control characters like \x0b stay visible to validation.
      names = list(
        dict.fromkeys(
          name for line in stdout.split("\n") if (name := line.rstrip("\r").strip(" "))
        )
      )
      for name in names:
        try:
          _check_app_account(spec, browser, name)
        except ValueError as e:
          raise RuntimeError(
            f"{spec.app}'s accounts command printed an invalid account: {e}"
          ) from None
      return {"accounts": names}


def _start(request: dict[str, Any], ctx: KelsoCtx) -> dict[str, Any]:
  spec = _asked_app(request, ctx)
  route = _route(request)
  if reason := _not_on_gateway(spec, route, ctx):
    return {"refused": reason}
  app_account = request.get("app_account")
  if app_account is None:
    return {}
  browser = _route_browser(spec, route)
  if isinstance(browser, str):
    return {"refused": browser}
  try:
    _check_app_account(spec, browser, app_account)
  except ValueError as e:
    return {"refused": str(e)}
  accepts = _accepts(request)
  origin = _origin(request)
  found = sign_in(spec, route, app_account, ctx)
  if isinstance(found, SessionSignIn):
    payload: dict[str, Any] = {
      "do": "start",
      "app": str(spec.app),
      "route": route,
      "app_account": app_account,
      "app_session_id": request.get("app_session_id"),
      "accepts": accepts,
    }
    if origin is not None:
      payload["origin"] = origin
    return _run_command(spec, found.command, payload, ctx)
  assert isinstance(found, HeaderSignIn)
  if "headers" not in accepts:
    raise ValueError(
      f"{spec.app} is signed in to with headers, which this request does not accept"
    )
  result: dict[str, Any] = {"headers": found.headers}
  if found.entry_path:
    result["entry_path"] = found.entry_path
  return result


_RESULT_KEYS = {"headers", "cookies", "local_storage", "entry_path", "session"}
_RESULT_KEYS |= {"expires_in", "refused", "session_token"}
_PARTS = ("headers", "cookies", "local_storage")
COMMAND_SECONDS = 15
_LONGEST_SECONDS = 10 * 365 * 86400


def _exec_command(
  spec: AppSpec,
  command_name: str,
  ctx: KelsoCtx,
  *,
  input_text: str | None = None,
  label: str = "sign-in command",
) -> tuple[str, str]:
  command = spec.commands[command_name]
  state = ctx.run_state(spec.app)
  running = {c.run_unit for c in state.containers if c.state.lower() == "running"}
  if command.run_unit not in running:
    raise ValueError(
      f"{spec.app} is not running; start it with `kelso start {spec.app}`"
    )
  argv = command_argv(spec.run_units[command.run_unit], command, [])
  try:
    done = subprocess.run(
      [DOCKER, "compose", "exec", "-T", command.run_unit, *argv],
      cwd=state.run_path,
      env={**os.environ, **compose_env(spec.app, ctx)},
      input=input_text,
      capture_output=True,
      text=True,
      timeout=COMMAND_SECONDS,
    )
  except subprocess.TimeoutExpired:
    raise RuntimeError(
      f"{spec.app}'s {label} did not finish in {COMMAND_SECONDS} seconds"
    ) from None
  said = done.stderr.strip().splitlines()
  why = f": {said[-1]}" if said else ""
  if done.returncode != 0:
    raise RuntimeError(f"{spec.app}'s {label} failed (exit {done.returncode}){why}")
  return done.stdout, why


def _run_command(
  spec: AppSpec,
  command: str,
  request: dict[str, Any],
  ctx: KelsoCtx,
) -> dict:
  # Its output holds secrets: never log it.
  if not request.get("app_session_id"):
    raise ValueError(f"{spec.app} starts an app session, which needs an app_session_id")
  stdout, why = _exec_command(spec, command, ctx, input_text=json.dumps(request))
  try:
    result = json.loads(stdout)
  except ValueError:
    result = None
  if not isinstance(result, dict):
    raise RuntimeError(f"{spec.app}'s sign-in command did not print a JSON object{why}")
  _check_result(spec, request, result)
  return result


def _check_result(spec: AppSpec, request: dict[str, Any], result: dict) -> None:
  def bad(what: str) -> RuntimeError:
    return RuntimeError(f"{spec.app}'s sign-in command printed {what}")

  if unknown := sorted(set(result) - _RESULT_KEYS):
    raise bad("keys a result cannot hold: " + ", ".join(unknown))
  accepts = request.get("accepts", ())
  for part in _PARTS:
    if part not in result:
      continue
    value = result[part]
    if not isinstance(value, dict) or not all(
      isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
      raise bad(f"{part} that is not an object of strings")
    if part not in accepts:
      raise RuntimeError(
        f"{spec.app} gives {part} at sign-in, which this request does not accept"
      )
  if "refused" in result and not isinstance(result["refused"], str):
    raise bad("refused that is not a string")
  if "session" in result and not isinstance(result["session"], bool):
    raise bad("session that is not true or false")
  match result:
    case {"session_token": str() as token} if token and result.get("session"):
      pass
    case {"session_token": _}:
      raise bad("a session_token without a session or nonempty token")
  expires = result.get("expires_in", 1)
  if (
    not isinstance(expires, int)
    or isinstance(expires, bool)
    or not 1 <= expires <= _LONGEST_SECONDS
  ):
    raise bad("expires_in that is not a whole number of seconds, ten years at most")
  path = result.get("entry_path", "/")
  if (
    not isinstance(path, str)
    or not path.startswith("/")
    or path.startswith("//")
    or "\r" in path
    or "\n" in path
  ):
    raise bad("entry_path that is not a path starting with a single /")


def ask_host(
  address: HostAddress, request: dict[str, Any], timeout: float = COMMAND_SECONDS + 10
) -> dict[str, Any]:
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
