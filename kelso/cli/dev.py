import argparse
import json
from dataclasses import asdict
from pathlib import Path

from kelso.lib.bundle import KLSO_MD_SUFFIX, KLSO_SUFFIX
from kelso.lib.bundle_check import Finding, check_bundle
from kelso.lib.kelso import KelsoCtx


def register(subparsers) -> None:
  parser = subparsers.add_parser("dev", help="Tools for writing an app")
  sub = parser.add_subparsers(dest="dev_command", required=True)

  check = sub.add_parser(
    "check",
    help="Check an app bundle without loading it",
    description=(
      "Reads a bundle and reports everything wrong with it at once: a manifest "
      "kelso would refuse, files the manifest names that are missing, a start "
      "script that is not executable. Warnings are guesses worth a look: an "
      "image with no version, a server that seems to listen on loopback or on "
      "another port than its route. Nothing is loaded, pulled or run. Exits 1 "
      "when there are problems; warnings alone exit 0."
    ),
  )
  check.add_argument(
    "bundle",
    metavar="PATH",
    help=f"Path to a {KLSO_SUFFIX} folder or {KLSO_MD_SUFFIX} file",
  )
  check.add_argument(
    "--json",
    action="store_true",
    help="Print the findings as JSON: problems and warnings, each a subject and a message",
  )
  check.set_defaults(func=_check)


def _check(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  path = Path(args.bundle).expanduser().resolve()
  report = check_bundle(path)
  if args.json:
    print(
      json.dumps(
        {
          "problems": [asdict(f) for f in report.problems],
          "warnings": [asdict(f) for f in report.warnings],
        }
      )
    )
  elif not report.problems and not report.warnings:
    print(f"No problems found in {path.name}")
  else:
    _section("Problems", report.problems)
    _section("Warnings", report.warnings)
  if report.problems:
    raise SystemExit(1)


def _section(title: str, findings: tuple[Finding, ...]) -> None:
  if not findings:
    return
  print(f"{title}:")
  for finding in findings:
    line = (
      f"{finding.subject}: {finding.message}" if finding.subject else finding.message
    )
    print(f"  {line}")
