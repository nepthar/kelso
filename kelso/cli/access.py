import argparse

from kelso.lib import kelsod_access
from kelso.lib.kelso import KelsoCtx
from kelso.lib.kelsod_access import CALLER_FORMS, Realm


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "access", help="Access tokens for calling kelsod over HTTPS"
  )
  parser.set_defaults(func=lambda args, ctx: parser.print_help())
  sub = parser.add_subparsers(dest="access_command")

  new = sub.add_parser(
    "new", help="Make an access token and print it, this once; kelso keeps a hash"
  )
  new.add_argument(
    "realm",
    choices=list(Realm),
    help=(
      "What the token reaches: admin, everything; app, metrics and icons; "
      "sign_in, starting app sign-ins, including on other hosts over ssh"
    ),
  )
  new.add_argument("caller", help=f"Who will hold it: {CALLER_FORMS}")
  new.set_defaults(func=run_new)

  sub.add_parser("list", help="List access tokens").set_defaults(func=run_list)

  revoke = sub.add_parser("revoke", help="Delete an access token")
  revoke.add_argument("id", help="The token's id, from `kelso access list`")
  revoke.set_defaults(func=run_revoke)


def run_new(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  print(kelsod_access.issue(ctx.config, args.realm, args.caller))


def run_list(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  for grant in kelsod_access.grants(ctx.config):
    print(f"{grant.id}\t{grant.realm}\t{grant.caller}\t{grant.issued}")


def run_revoke(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  kelsod_access.revoke(ctx.config, args.id)
