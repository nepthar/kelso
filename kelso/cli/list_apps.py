import argparse

from kelso.lib.groups import FILTERS, listed
from kelso.lib.kelso import KelsoCtx


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "list",
    help="Print the ids of the loaded apps that match, one to a line",
    description=(
      "Prints app ids and nothing else, to hand to another command: "
      "`kelso restart $(kelso list needs_restart)`."
    ),
    epilog="\n".join(f"  {name:<15}{desc}" for name, (desc, _) in FILTERS.items()),
    formatter_class=argparse.RawDescriptionHelpFormatter,
  )
  parser.add_argument(
    "which",
    nargs="?",
    choices=list(FILTERS),
    default="all",
    metavar="WHICH",
    help="Which apps (default: all); the choices are below",
  )
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  for app in listed(ctx, args.which):
    print(app)
