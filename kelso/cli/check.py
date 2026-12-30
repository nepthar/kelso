import argparse
import json
from dataclasses import asdict
from pathlib import Path

from kelso.lib.bundle import KLSO_MD_SUFFIX, KLSO_SUFFIX
from kelso.lib.bundle_check import check_bundle
from kelso.lib.diagnostics import DiagnosticReport
from kelso.lib.kelso import KelsoCtx


def register(subparsers) -> None:
  check = subparsers.add_parser(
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
  check.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  path = Path(args.bundle).expanduser().resolve()
  report = check_bundle(path)
  print_report(report, args.json, f"No problems found in {path.name}")


def print_report(report: DiagnosticReport, as_json: bool, clear_message: str) -> None:
  if as_json:
    print(json.dumps(asdict(report)))
  elif not report.problems and not report.warnings:
    print(clear_message)
  else:
    for title, findings in (
      ("Problems", report.problems),
      ("Warnings", report.warnings),
    ):
      if findings:
        print(f"{title}:")
        for finding in findings:
          subject = f"{finding.subject}: " if finding.subject else ""
          print(f"  {subject}{finding.message}")
  if report.problems:
    raise SystemExit(1)
