import argparse

from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import SECRET_SHOWN
from kelso.lib.sign_in import NoSignIn, sign_in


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
  result = sign_in(spec, args.account, ctx)
  if isinstance(result, NoSignIn):
    raise ValueError(result.reason)
  for name, value in result.headers.items():
    print(f"{name}: {SECRET_SHOWN if name in result.secret_headers else value}")
