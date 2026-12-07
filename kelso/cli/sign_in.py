import argparse

from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import load_run_data
from kelso.lib.sign_in import check_account, fixed_headers, require_sign_in


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "sign-in", help="Check how a gateway would sign a visitor into an app"
  )
  parser.set_defaults(func=lambda args, ctx: parser.print_help())
  sub = parser.add_subparsers(dest="sign_in_command")

  test = sub.add_parser(
    "test",
    help="Print what a gateway would send for an app account, secrets hidden",
  )
  test.add_argument("app_id", help="App ID")
  test.add_argument("account", help="App account to sign in as")
  test.set_defaults(func=run_test)


def run_test(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app_id, prefer_loaded=True)
  spec = ctx.require_loaded_spec(app)
  sign_in = require_sign_in(spec)
  if sign_in.level != "header":
    raise ValueError(
      f"{app} signs in at the {sign_in.level} level, which "
      "`kelso sign-in test` cannot run yet; it checks the header level only"
    )
  check_account(spec, args.account)
  headers = fixed_headers(spec, load_run_data(spec, ctx), show_secrets=False)
  print(f"{sign_in.user_header}: {args.account}")
  for name, value in headers.items():
    print(f"{name}: {value}")
