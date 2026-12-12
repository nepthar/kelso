"""Signing a visitor in to an app as one of its accounts, from its `[sign_in]`.

Kelso works out what a sign-in takes; a gateway app decides who gets one.
"""

import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

from kelso.lib.app_config import resolve_value
from kelso.lib.apps import AppID
from kelso.lib.docker import DOCKER, load_kelso_run_unit_status
from kelso.lib.gateways import PROVIDERS
from kelso.lib.kelso import KelsoCtx
from kelso.lib.kproxy import KPROXY_SERVICE
from kelso.lib.lifecycle.run import compose_env
from kelso.lib.manifest import PROXIED_MODES, SIGN_IN_SECRET, PortType, SignInEntry
from kelso.lib.path_patterns import MAX_PATTERNS, matches_every_path, pattern_problem
from kelso.lib.run_layout import command_argv, loaded_routes, network_mode
from kelso.lib.spec import AppSpec
from kelso.lib.typed_ports import PRIVATE_ADDRESS, TypedPort, app_port
from kelso.lib.util import EnvTemplate

logger = logging.getLogger("kelso.sign_in")


@dataclass(frozen=True)
class HeaderSignIn:
  headers: dict[str, str]
  secret_headers: frozenset[str]
  entry_path: str | None


@dataclass(frozen=True)
class SessionSignIn:
  command: str | None
  service: str | None


@dataclass(frozen=True)
class NoSignIn:
  reason: str


SignIn = HeaderSignIn | SessionSignIn | NoSignIn


def sign_in(spec: AppSpec, account: str, ctx: KelsoCtx) -> SignIn:
  entry = spec.sign_in
  if reason := _no_sign_in(spec):
    return NoSignIn(reason)
  assert entry is not None
  _check_account(spec, entry, account)
  if entry.level == "session":
    return SessionSignIn(entry.command, entry.service)
  assert entry.user_header is not None
  values = _config_values(spec, entry, ctx)
  headers = {entry.user_header: account}
  secret: set[str] = set()
  for header, template in entry.headers.items():
    parsed = EnvTemplate(template)
    headers[header] = parsed.substitute(values)
    if any(spec.config[ref].secret for ref in parsed.get_identifiers()):
      secret.add(header)
  return HeaderSignIn(headers, frozenset(secret), entry.entry_path)


def _no_sign_in(spec: AppSpec) -> str | None:
  if spec.sign_in is None:
    return f"{spec.app}'s manifest has no [sign_in] section"
  if spec.sign_in.level is None:
    return f"{spec.app}'s [sign_in] has no level, only open_paths"
  return None


def on_sign_in_gateway(spec: AppSpec, ctx: KelsoCtx) -> bool:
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
    value = resolve_value(spec, store, name).value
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
  if do == "start":
    return _start(request, ctx)
  if do == "end":
    spec = _asked_app(request, ctx)
    if spec.sign_in is None or spec.sign_in.level != "session":
      return {}
    # Skips on_sign_in_gateway so a gateway can still end sessions after unrouting an app.
    payload = {
      "do": "end",
      "app": str(spec.app),
      "session_id": request.get("session_id"),
    }
    return _start_or_end(spec, payload, ctx)
  if do in ("describe", "check"):
    return _describe_or_check(do, request, ctx)
  raise ValueError(f"kelso does not know the request {do!r}")


def _accepts(request: dict[str, Any]) -> list[str]:
  raw = request.get("accepts", [])
  if not isinstance(raw, list) or not all(isinstance(part, str) for part in raw):
    raise ValueError("accepts must be a list of part names")
  return raw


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
  if reason := _no_sign_in(spec):
    return {"refused": reason}
  assert spec.sign_in is not None
  try:
    _check_account(spec, spec.sign_in, account)
  except ValueError as e:
    return {"refused": str(e)}
  accepts = _accepts(request)
  origin = _origin(request)
  found = sign_in(spec, account, ctx)
  if isinstance(found, SessionSignIn):
    payload: dict[str, Any] = {
      "do": "start",
      "app": str(spec.app),
      "account": account,
      "session_id": request.get("session_id"),
      "accepts": accepts,
    }
    if origin is not None:
      payload["origin"] = origin
    return _start_or_end(spec, payload, ctx)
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
_RESULT_KEYS |= {"expires_in", "refused"}
_PARTS = ("headers", "cookies", "local_storage")
COMMAND_SECONDS = 15
_LONGEST_SECONDS = 10 * 365 * 86400


def _start_or_end(spec: AppSpec, request: dict[str, Any], ctx: KelsoCtx) -> dict:
  # Its result holds secrets: never log it.
  if not request.get("session_id"):
    raise ValueError(f"{spec.app} starts an app session, which needs a session_id")
  assert spec.sign_in is not None
  if spec.sign_in.service is not None:
    result = _call_service(spec, request, ctx, COMMAND_SECONDS)
    _check_result(spec, request, result, "sign-in service gave")
  else:
    result = _run_command(spec, request, ctx)
    _check_result(spec, request, result, "sign-in command printed")
  return result


def _run_command(spec: AppSpec, request: dict[str, Any], ctx: KelsoCtx) -> dict:
  assert spec.sign_in is not None and spec.sign_in.command is not None
  command = spec.commands[spec.sign_in.command]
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
      input=json.dumps(request),
      capture_output=True,
      text=True,
      timeout=COMMAND_SECONDS,
    )
  except subprocess.TimeoutExpired:
    raise RuntimeError(
      f"{spec.app}'s sign-in command did not finish in {COMMAND_SECONDS} seconds"
    ) from None
  said = done.stderr.strip().splitlines()
  why = f": {said[-1]}" if said else ""
  if done.returncode != 0:
    raise RuntimeError(
      f"{spec.app}'s sign-in command failed (exit {done.returncode}){why}"
    )
  try:
    result = json.loads(done.stdout)
  except ValueError:
    result = None
  if not isinstance(result, dict):
    raise RuntimeError(f"{spec.app}'s sign-in command did not print a JSON object{why}")
  return result


def _check_result(
  spec: AppSpec, request: dict[str, Any], result: dict, gave: str
) -> None:
  def bad(what: str) -> RuntimeError:
    return RuntimeError(f"{spec.app}'s {gave} {what}")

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


SERVICE_PATH = "/sign-in"
CHECK_SECONDS = 2
MAX_ANSWER = 1024 * 1024
_MAX_HEAD = 64 * 1024
_VISIBLE = re.compile(r"[\x21-\x7e]+")
RUNNING_SECONDS = 5
_running: dict[str, tuple[float, frozenset[str]]] = {}


class _Late(Exception): ...


def _call_service(
  spec: AppSpec, request: dict[str, Any], ctx: KelsoCtx, seconds: float
) -> dict:
  assert spec.sign_in is not None and spec.sign_in.service is not None
  who = f"{spec.app}'s sign-in service"
  port = app_port(str(spec.app), PortType.SIGN_IN, ctx)
  secret = resolve_value(spec, ctx.app_store(spec.app), SIGN_IN_SECRET).value
  if port is None or not secret:
    raise RuntimeError(
      f"{who} has no port or secret; load it again with `kelso load {spec.app}`"
    )
  if not _VISIBLE.fullmatch(secret):
    raise RuntimeError(
      f"{spec.app}'s sign_in_secret holds characters a header cannot carry; set "
      f"a new one with `kelso config {spec.app} {SIGN_IN_SECRET}=-`"
    )
  wanted = {spec.sign_in.service}
  if network_mode(spec, ctx) in PROXIED_MODES:
    wanted.add(KPROXY_SERVICE)
  if not wanted <= _running_units(str(spec.app)):
    raise ValueError(f"{who} is not running; start it with `kelso start {spec.app}`")
  try:
    status, body = _exchange(port, json.dumps(request).encode(), secret, seconds)
  except (_Late, TimeoutError):
    raise RuntimeError(f"{who} did not answer in {seconds:g} seconds") from None
  except ValueError as e:
    raise RuntimeError(f"{who} {e}") from None
  except OSError as e:
    raise RuntimeError(f"{who} could not be reached: {e}") from None
  if secret.encode() in body:
    raise RuntimeError(f"{who} answered with kelso's secret in it")
  if status != 200:
    raise RuntimeError(f"{who} failed (HTTP {status}){_said(body)}")
  try:
    result = json.loads(body)
  except ValueError:
    result = None
  if not isinstance(result, dict):
    raise RuntimeError(f"{who} did not answer a JSON object")
  return result


def _running_units(app: str) -> frozenset[str]:
  now = time.monotonic()
  seen = _running.get(app)
  if seen is None or now - seen[0] > RUNNING_SECONDS:
    units = load_kelso_run_unit_status().get(app, ())
    running = frozenset(u.run_unit for u in units if u.state.lower() == "running")
    seen = _running[app] = (now, running)
  return seen[1]


def _exchange(
  port: TypedPort, body: bytes, secret: str, seconds: float
) -> tuple[int, bytes]:
  deadline = time.monotonic() + seconds

  def left() -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      raise _Late
    return remaining

  request = (
    f"POST {SERVICE_PATH} HTTP/1.0\r\n"
    f"Host: {PRIVATE_ADDRESS}:{port.host_port}\r\n"
    "Content-Type: application/json\r\n"
    f"Content-Length: {len(body)}\r\n"
    f"Authorization: Bearer {secret}\r\n"
    "Connection: close\r\n\r\n"
  ).encode()
  address = (PRIVATE_ADDRESS, port.host_port)
  with socket.create_connection(address, timeout=left()) as sock:
    sock.settimeout(left())
    sock.sendall(request + body)
    received = b""
    head: tuple[int, int | None] | None = None
    while True:
      if head is None:
        end = received.find(b"\r\n\r\n")
        if (end if end >= 0 else len(received)) > _MAX_HEAD:
          raise ValueError("answered with headers over 64 KiB")
        if end >= 0:
          head, received = _head(received[:end]), received[end + 4 :]
      if head is not None:
        status, length = head
        if len(received) > MAX_ANSWER or (length or 0) > MAX_ANSWER:
          raise ValueError("answered more than 1 MiB")
        if length is not None and len(received) >= length:
          return status, received[:length]
      sock.settimeout(left())
      chunk = sock.recv(65536)
      if not chunk:
        break
      received += chunk
  if head is None:
    raise ValueError("closed the connection without an HTTP answer")
  if head[1] is not None:
    raise ValueError("closed the connection before the end of its answer")
  return head[0], received


_STATUS = re.compile(r"HTTP/1\.[01] ([1-5][0-9][0-9])(?: .*)?")


def _head(head: bytes) -> tuple[int, int | None]:
  status, *lines = head.decode("latin-1").split("\r\n")
  found = _STATUS.fullmatch(status)
  if found is None:
    raise ValueError("did not answer HTTP")
  length = None
  for line in lines:
    name, _, value = line.partition(":")
    if name.strip().lower() == "content-length":
      if not value.strip().isdigit():
        raise ValueError("answered a Content-Length that is not a number")
      length = int(value.strip())
  return int(found[1]), length


def _said(body: bytes) -> str:
  try:
    said = json.loads(body).get("error")
  except (ValueError, AttributeError):
    return ""
  return f": {said.splitlines()[0]}" if isinstance(said, str) and said else ""


def _describe_or_check(do: str, request: dict[str, Any], ctx: KelsoCtx) -> dict:
  spec = _asked_app(request, ctx)
  if spec.sign_in is None or spec.sign_in.service is None:
    has = (
      "signs in with a command, not a sign-in service"
      if spec.sign_in and spec.sign_in.command
      else "has no sign-in service"
    )
    raise ValueError(
      f"{spec.app} {has}; {do} is only for an app with one ([sign_in] service)"
    )
  payload = {"do": do, "app": str(spec.app)}
  if do == "check":
    payload |= _check_request(request)
  if not on_sign_in_gateway(spec, ctx):
    return _refuse(
      spec, do, "it has no route on a gateway provider that signs visitors in"
    )
  try:
    result = _call_service(spec, payload, ctx, CHECK_SECONDS)
    if do == "describe":
      _check_describe(result)
    else:
      _check_session(result, payload)
  except (RuntimeError, ValueError) as e:
    return _refuse(spec, do, str(e))
  except Exception as e:  # noqa: BLE001 - a result kelso cannot read is a no
    return _refuse(spec, do, f"kelso could not read its answer ({type(e).__name__})")
  return result


def _refuse(spec: AppSpec, do: str, why: str) -> dict:
  logger.warning("refused %s for %s: %s", do, spec.app, why)
  return {"refused": f"kelso refused {do} for {spec.app}: {why}"}


_METHOD = re.compile(r"[A-Z]{1,16}")
_PRINTABLE = re.compile(r"[\x21-\x7e]*")
_HEADER = re.compile(r"[a-z0-9!#$%&'*+.^_`|~-]{1,64}")
_LONGEST_FIELD = 8192
MAX_HEADERS = 100


def _check_request(request: dict[str, Any]) -> dict[str, Any]:
  method, path = request.get("method"), request.get("path")
  query, headers = request.get("query"), request.get("headers")
  client = request.get("client")
  if not isinstance(method, str) or not _METHOD.fullmatch(method):
    raise ValueError("check needs method, such as GET")
  for name, value in (("path", path), ("query", query)):
    if (
      not isinstance(value, str)
      or len(value) > _LONGEST_FIELD
      or not _PRINTABLE.fullmatch(value)
    ):
      raise ValueError(f"check needs {name} as it arrived, printable and unspaced")
  assert isinstance(path, str)
  if not path.startswith("/"):
    raise ValueError("check needs path starting with /")
  if (
    not isinstance(headers, dict)
    or len(headers) > MAX_HEADERS
    or not all(
      isinstance(k, str)
      and _HEADER.fullmatch(k)
      and isinstance(v, str)
      and len(v) <= _LONGEST_FIELD
      and not any(c in v for c in "\r\n\0")
      for k, v in headers.items()
    )
  ):
    raise ValueError(
      "check needs headers, an object of lower-case names and one-line values"
    )
  try:
    if not isinstance(client, str):
      raise ValueError
    ipaddress.ip_address(client)
  except ValueError:
    raise ValueError("check needs client, the visitor's IP address") from None
  return {
    "method": method,
    "path": path,
    "query": query,
    "headers": headers,
    "client": client,
  }


DESCRIBE_KINDS = ("open", "login", "sign_out")


def _check_describe(result: dict) -> None:
  if unknown := sorted(set(result) - {*DESCRIBE_KINDS, "ignore_case"}):
    raise ValueError("describe gave keys it cannot hold: " + ", ".join(unknown))
  if not isinstance(result.get("ignore_case", False), bool):
    raise ValueError("describe gave ignore_case that is not true or false")
  for kind in DESCRIBE_KINDS:
    listed = result.get(kind, [])
    if not isinstance(listed, list) or not all(isinstance(p, str) for p in listed):
      raise ValueError(f"describe gave {kind} that is not a list of patterns")
  if sum(len(result.get(kind, [])) for kind in DESCRIBE_KINDS) > MAX_PATTERNS:
    raise ValueError(f"describe gave more than {MAX_PATTERNS} patterns")
  for kind in DESCRIBE_KINDS:
    for pattern in result.get(kind, []):
      if problem := pattern_problem(pattern):
        raise ValueError(f"describe gave the pattern {pattern[:64]!r}, which {problem}")
      if kind != "sign_out" and matches_every_path(pattern):
        raise ValueError(
          f"describe gave {kind} the pattern {pattern!r}, which matches every path"
        )


LONGEST_SESSION_SECONDS = 300
MAX_MATCHERS = 8
SHORTEST_MATCH = 16
LONGEST_MATCH = 1024
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}")
_QUERY_NAME = re.compile(r"[A-Za-z0-9._~-]{1,64}")


def _check_session(result: dict, request: dict[str, Any]) -> None:
  if "refused" in result:
    if set(result) != {"refused"} or not isinstance(result["refused"], str):
      raise ValueError("check gave refused beside other keys, or not as text")
    return
  keys = {"session", "account", "valid_for", "match"}
  if set(result) != keys:
    raise ValueError(
      "check gave keys other than session, account, valid_for and match, or "
      "left one out"
    )
  session, account = result["session"], result["account"]
  valid_for, match = result["valid_for"], result["match"]
  if not isinstance(session, str) or not _SESSION_ID.fullmatch(session):
    raise ValueError(
      "check gave a session that is not up to 64 letters, digits, - or _"
    )
  if (
    not isinstance(account, str)
    or not account
    or len(account) > 256
    or not account.isprintable()
  ):
    raise ValueError("check gave an account that is not one line of text")
  if (
    not isinstance(valid_for, int)
    or isinstance(valid_for, bool)
    or not 1 <= valid_for <= LONGEST_SESSION_SECONDS
  ):
    raise ValueError(
      "check gave valid_for that is not whole seconds, "
      f"{LONGEST_SESSION_SECONDS} at most"
    )
  if not isinstance(match, list) or not 1 <= len(match) <= MAX_MATCHERS:
    raise ValueError(f"check gave match that is not a list of 1 to {MAX_MATCHERS}")
  texts = []
  for matcher in match:
    text = _matcher_text(matcher)
    if text is None:
      raise ValueError(
        'check gave a matcher that is not {"header": name, "contains": text} or '
        '{"query": name, "equals": text}, with a name of token characters and '
        f"text of {SHORTEST_MATCH} to {LONGEST_MATCH} printable characters"
      )
    texts.append(text)
  anchors = [t for m, t in zip(match, texts, strict=True) if _satisfies(request, m)]
  if not anchors:
    raise ValueError("check gave a match that the request it checked does not satisfy")
  if not any(all(a in t or t in a for t in texts) for a in anchors):
    raise ValueError("check gave matchers that are not all the same credential")


def _matcher_text(matcher: Any) -> str | None:
  if not isinstance(matcher, dict):
    return None
  if set(matcher) == {"header", "contains"}:
    name, text, rule = matcher["header"], matcher["contains"], _HEADER_NAME
  elif set(matcher) == {"query", "equals"}:
    name, text, rule = matcher["query"], matcher["equals"], _QUERY_NAME
  else:
    return None
  if (
    isinstance(name, str)
    and rule.fullmatch(name)
    and isinstance(text, str)
    and SHORTEST_MATCH <= len(text) <= LONGEST_MATCH
    and text.isprintable()
  ):
    return text
  return None


def _satisfies(request: dict[str, Any], matcher: dict) -> bool:
  if "header" in matcher:
    return matcher["contains"] in request["headers"].get(matcher["header"].lower(), "")
  values = parse_qs(request["query"], keep_blank_values=True).get(matcher["query"], [])
  return matcher["equals"] in values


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
