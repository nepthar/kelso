import argparse

from kelso.cli.check import print_report
from kelso.lib.doctor import diagnose
from kelso.lib.kelso import KelsoCtx


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "doctor", help="Report orphaned or inconsistent Kelso state"
  )
  parser.add_argument(
    "--json",
    action="store_true",
    help="Print the findings as JSON: problems and warnings, each a subject and a message",
  )
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with ctx.kelso_lock("doctor"):
    prognosis = diagnose(ctx)

  print_report(prognosis, args.json, "No problems found")
