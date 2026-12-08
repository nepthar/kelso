"""Signing a visitor in to an app as one of its accounts, from its `[sign_in]`.

Kelso works out what a sign-in takes; a gateway app decides who gets one.
"""

from dataclasses import dataclass

from kelso.lib.gateways import PROVIDERS
from kelso.lib.kelso import KelsoCtx
from kelso.lib.manifest import SignInEntry
from kelso.lib.run_layout import SECRET_SHOWN, loaded_routes
from kelso.lib.spec import AppSpec
from kelso.lib.util import EnvTemplate


@dataclass(frozen=True)
class HeaderSignIn:
  """The `header` level: a gateway sends `headers` on every request."""

  headers: dict[str, str]
  # Where the browser goes first, if the app reads its sign-in on one page.
  entry_path: str | None


@dataclass(frozen=True)
class NoSignIn:
  """The app cannot be signed in to, whatever the account."""

  reason: str


# One variant per `[sign_in]` level, plus the refusal.
SignIn = HeaderSignIn | NoSignIn


def sign_in(
  spec: AppSpec,
  account: str,
  ctx: KelsoCtx,
  *,
  via_gateway: bool = True,
  hide_secrets: bool = False,
) -> SignIn:
  """What signs a visitor in to `spec`'s app as `account`.

  `via_gateway` also requires a route on a gateway that signs in. Raises
  ValueError for an account the app does not have or a config left unset.
  """
  entry = spec.sign_in
  if entry is None:
    return NoSignIn(f"{spec.app}'s manifest has no [sign_in] section")
  if via_gateway and not _on_sign_in_gateway(spec, ctx):
    return NoSignIn(
      f"{spec.app} has no route on a gateway provider that signs visitors in"
    )
  _check_account(spec, entry, account)
  values = _config_values(spec, entry, ctx, hide_secrets)
  headers = {entry.user_header: account}
  for header, template in entry.headers.items():
    headers[header] = EnvTemplate(template).substitute(values)
  return HeaderSignIn(headers, entry.entry_path)


def _on_sign_in_gateway(spec: AppSpec, ctx: KelsoCtx) -> bool:
  providers = ctx.config.gateway_providers
  return any(
    tag in providers
    and (cls := PROVIDERS.get(providers[tag].kind)) is not None
    and cls.SUPPORTS_SIGN_IN
    for route in loaded_routes(spec.app, ctx).values()
    for tag in route.providers
  )


def _check_account(spec: AppSpec, entry: SignInEntry, account: str) -> None:
  if not account or "\r" in account or "\n" in account:
    raise ValueError(f"{spec.app}: app account cannot be empty or contain newlines")
  if entry.accounts and account not in entry.accounts:
    raise ValueError(
      f"{spec.app} has no app account {account!r}; its manifest lists "
      + ", ".join(entry.accounts)
    )


def _config_values(
  spec: AppSpec, entry: SignInEntry, ctx: KelsoCtx, hide_secrets: bool
) -> dict[str, str]:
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
    values[name] = SECRET_SHOWN if hide_secrets and config.secret else value
  return values
