"""What a gateway sends an app to sign a visitor in, from the app's `[sign_in]`.

Kelso resolves it; a gateway app decides who is signed in.
"""

from kelso.lib.manifest import SignInEntry
from kelso.lib.run_layout import SECRET_SHOWN
from kelso.lib.spec import AppSpec
from kelso.lib.store import AppStore
from kelso.lib.util import EnvTemplate


def require_sign_in(spec: AppSpec) -> SignInEntry:
  if spec.sign_in is None:
    raise ValueError(f"{spec.app}'s manifest has no [sign_in] section")
  return spec.sign_in


def check_account(spec: AppSpec, account: str) -> None:
  if not account or "\r" in account or "\n" in account:
    raise ValueError(f"{spec.app}: app account cannot be empty or contain newlines")
  accounts = require_sign_in(spec).accounts
  if accounts and account not in accounts:
    raise ValueError(
      f"{spec.app} has no app account {account!r}; its manifest lists "
      + ", ".join(accounts)
    )


def sign_in_headers(
  spec: AppSpec, store: AppStore, account: str, *, hide_secrets: bool = True
) -> dict[str, str]:
  """Every header a gateway sends for `account`. Raises if a needed config is unset."""
  sign_in = require_sign_in(spec)
  check_account(spec, account)
  values: dict[str, str] = {}
  for name in sign_in.config_refs:
    config = spec.config[name]
    is_secret, value = store.get_config(name)
    if value is None:
      value = (
        config.default if (config.has_default() or config.optional_secret) else None
      )
    elif is_secret != config.secret:
      value = None
    if not value:
      raise ValueError(
        f"{spec.app}: [sign_in] headers needs config {name}, which is unset. "
        f"Set it with `kelso config {spec.app} {name}="
        f"{'-' if config.secret else '<value>'}`"
      )
    values[name] = SECRET_SHOWN if hide_secrets and config.secret else value
  headers = {sign_in.user_header: account}
  for header, template in sign_in.headers.items():
    headers[header] = EnvTemplate(template).substitute(values)
  return headers
