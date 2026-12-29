from typing import Any

from kelso.lib.apps import AppID
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import SessionBrowserSignIn
from kelso.lib.sign_in import (
  HeaderSignIn,
  NoSignIn,
  SessionSignIn,
  on_sign_in_gateway,
  read_accounts,
  route_browser,
  run_session_command,
  sign_in,
)
from kelso.lib.spec import AppSpec


class SignInRefused(ValueError):
  pass


def apps(ctx: KelsoCtx) -> list[str]:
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


def _on_gateway(ctx: KelsoCtx, app: AppID, route: str) -> AppSpec:
  spec = ctx.loaded_spec(app)
  if spec is None:
    raise ValueError(f"No loaded app {str(app)!r}")
  if not on_sign_in_gateway(spec, ctx, route):
    raise SignInRefused(
      f"{spec.app}'s route {route} is not on a gateway provider that signs visitors in"
    )
  return spec


def accounts(ctx: KelsoCtx, app: AppID, route: str) -> list[str]:
  spec = _on_gateway(ctx, app, route)
  match route_browser(spec, route):
    case str() as reason:
      raise SignInRefused(reason)
    case browser:
      return read_accounts(spec, browser, ctx)


def start(
  ctx: KelsoCtx,
  app: AppID,
  route: str,
  *,
  app_account: str | None,
  session_id: str | None,
  accepts: list[str],
  origin: str | None,
) -> dict[str, Any]:
  spec = _on_gateway(ctx, app, route)
  if app_account is None:
    return {}
  match sign_in(spec, route, app_account, ctx):
    case NoSignIn(reason=reason):
      raise SignInRefused(reason)
    case SessionSignIn(command=command):
      payload: dict[str, Any] = {
        "do": "start",
        "app": str(spec.app),
        "route": route,
        "app_account": app_account,
        "app_session_id": session_id,
        "accepts": accepts,
      }
      if origin is not None:
        payload["origin"] = origin
      return run_session_command(spec, command, payload, ctx)
    case HeaderSignIn(headers=headers, entry_path=entry_path):
      if "headers" not in accepts:
        raise ValueError(
          f"{spec.app} is signed in to with headers, which this request does not accept"
        )
      result: dict[str, Any] = {"headers": headers}
      if entry_path:
        result["entry_path"] = entry_path
      return result


def end(ctx: KelsoCtx, app: AppID, route: str, session_id: str | None) -> dict:
  # The gateway can still end sessions after an app is unrouted.
  spec = ctx.loaded_spec(app)
  if spec is None:
    return {}
  entry = spec.routes.get(route)
  match entry.sign_in.browser if entry and entry.sign_in else None:
    case SessionBrowserSignIn(command=command):
      payload = {
        "do": "end",
        "app": str(app),
        "route": route,
        "app_session_id": session_id,
      }
      return run_session_command(spec, command, payload, ctx)
    case _:
      return {}
