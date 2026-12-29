"""Signing a visitor in to an app as one of its accounts, from a route's
`[sign_in.<route>]`.

Kelso works out what a sign-in takes; a gateway app decides who gets one.
"""

import json
import os
import subprocess
from dataclasses import dataclass
from typing import Any

from kelso.lib.app_config import resolve_value
from kelso.lib.compose import compose_env
from kelso.lib.docker import DOCKER
from kelso.lib.gateways import PROVIDERS
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import (
  BrowserSignIn,
  HeaderBrowserSignIn,
  SessionBrowserSignIn,
)
from kelso.lib.run_layout import command_argv, loaded_routes
from kelso.lib.spec import AppSpec
from kelso.lib.util import EnvTemplate, all_text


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
  browser = route_browser(spec, route)
  match browser:
    case str():
      return NoSignIn(browser)
  try:
    _check_app_account(spec, browser, app_account)
  except ValueError as e:
    return NoSignIn(str(e))
  match browser:
    case SessionBrowserSignIn(command=command):
      return SessionSignIn(command)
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


def route_browser(spec: AppSpec, route: str) -> BrowserSignIn | str:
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
  match app_account:
    case str() if app_account and app_account.isprintable():
      pass
    case _:
      raise ValueError(
        f"{spec.app}: app account cannot be empty or contain unprintable characters"
      )
  match browser:
    case HeaderBrowserSignIn() if not _fits_header(app_account):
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


def read_accounts(spec: AppSpec, browser: BrowserSignIn, ctx: KelsoCtx) -> list[str]:
  if browser.accounts_command is None:
    return []
  stdout, _ = _exec_command(
    spec, browser.accounts_command, ctx, label="accounts command"
  )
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
  return names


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


def run_session_command(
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
  match result:
    case dict():
      _check_result(spec, request, result)
      return result
    case _:
      raise RuntimeError(
        f"{spec.app}'s sign-in command did not print a JSON object{why}"
      )


def _check_result(spec: AppSpec, request: dict[str, Any], result: dict) -> None:
  def bad(what: str) -> RuntimeError:
    return RuntimeError(f"{spec.app}'s sign-in command printed {what}")

  if unknown := sorted(set(result) - _RESULT_KEYS):
    raise bad("keys a result cannot hold: " + ", ".join(unknown))
  accepts = request.get("accepts", ())
  for part in _PARTS:
    if part not in result:
      continue
    match result[part]:
      case dict() as value if all_text([*value, *value.values()]):
        pass
      case _:
        raise bad(f"{part} that is not an object of strings")
    if part not in accepts:
      raise RuntimeError(
        f"{spec.app} gives {part} at sign-in, which this request does not accept"
      )
  match result.get("refused", ""):
    case str():
      pass
    case _:
      raise bad("refused that is not a string")
  match result.get("session", False):
    case bool():
      pass
    case _:
      raise bad("session that is not true or false")
  match result:
    case {"session_token": str() as token} if token and result.get("session"):
      pass
    case {"session_token": _}:
      raise bad("a session_token without a session or nonempty token")
  match result.get("expires_in", 1):
    # True is an int too, equal to 1.
    case int() as expires if expires is not True and 1 <= expires <= _LONGEST_SECONDS:
      pass
    case _:
      raise bad("expires_in that is not a whole number of seconds, ten years at most")
  match result.get("entry_path", "/"):
    case str() as path if (
      path.startswith("/")
      and not path.startswith("//")
      and "\r" not in path
      and "\n" not in path
    ):
      pass
    case _:
      raise bad("entry_path that is not a path starting with a single /")
