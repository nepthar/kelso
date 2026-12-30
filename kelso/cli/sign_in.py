import argparse
import json
import sys
from typing import assert_never

from kelso.daemon.sign_in import answer
from kelso.lib.kelso import KelsoCtx
from kelso.lib.run_layout import SECRET_SHOWN
from kelso.lib.sign_in import (
  HeaderSignIn,
  NoSignIn,
  SessionSignIn,
  sign_in,
  sign_in_route,
)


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
  test.add_argument("--route", help="The route, when the app signs in on several")
  test.set_defaults(func=run_test)

  answer_ = sub.add_parser(
    "answer",
    help="Answer one sign-in request, JSON on stdin; what another host's kelsod runs",
  )
  answer_.set_defaults(func=run_answer)


def run_answer(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  try:
    request = json.loads(sys.stdin.read())
    if not isinstance(request, dict):
      raise ValueError("A sign-in request is one JSON object")
    print(json.dumps(answer(request, ctx)))
  except (ValueError, RuntimeError) as e:
    print(json.dumps({"error": str(e)}))
    raise SystemExit(1) from None


def run_test(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app_id, prefer_loaded=True)
  spec = ctx.require_loaded_spec(app)
  match sign_in(spec, args.route or sign_in_route(spec), args.account, ctx):
    case NoSignIn(reason=reason):
      raise ValueError(reason)
    case SessionSignIn(command=command):
      print(
        f"A gateway would run `kelso cmd {app} {command}`, which starts a "
        f"real app session as {args.account}, so this test does not run it"
      )
    case HeaderSignIn(headers=headers, secret_headers=secret):
      for name, value in headers.items():
        print(f"{name}: {SECRET_SHOWN if name in secret else value}")
    case other:
      assert_never(other)
