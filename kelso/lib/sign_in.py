"""What a gateway sends an app to sign a visitor in, from the app's `[sign_in]`.

Kelso only resolves it; a gateway app decides who is signed in.
"""

from kelso.lib.manifest import SignInEntry
from kelso.lib.run_layout import SECRET_SHOWN, AppRunData
from kelso.lib.spec import AppSpec
from kelso.lib.util import EnvTemplate


def require_sign_in(spec: AppSpec) -> SignInEntry:
  if spec.sign_in is None:
    raise ValueError(f"{spec.app}'s manifest has no [sign_in] section")
  return spec.sign_in


def fixed_headers(spec: AppSpec, run_data: AppRunData) -> dict[str, str]:
  """`[sign_in] headers` with config filled in and secrets hidden."""
  sign_in = require_sign_in(spec)
  values = {}
  for name in sign_in.config_refs:
    config = spec.config[name]
    value = run_data.config_values[name].value
    if not value:
      raise ValueError(
        f"{spec.app}: [sign_in] headers needs config {name}, which is unset. "
        f"Set it with `kelso config {spec.app} {name}="
        f"{'-' if config.secret else '<value>'}`"
      )
    values[name] = SECRET_SHOWN if config.secret else value
  return {
    header: EnvTemplate(value).substitute(values)
    for header, value in sign_in.headers.items()
  }


def check_account(spec: AppSpec, account: str) -> None:
  accounts = require_sign_in(spec).accounts
  if accounts and account not in accounts:
    raise ValueError(
      f"{spec.app} has no app account {account!r}; its manifest lists "
      + ", ".join(accounts)
    )
