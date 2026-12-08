import argparse

from kelso.lib.kelso import KelsoCtx
from kelso.lib.sign_in import sign_in_headers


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
  headers = sign_in_headers(spec, ctx.app_store(app), args.account, hide_secrets=True)
  for name, value in headers.items():
    print(f"{name}: {value}")
