import argparse
from collections.abc import Mapping
from typing import Any

from tabulate import tabulate

from kelso.cli.action import cli_action
from kelso.lib.access import access_card
from kelso.lib.kelso import KelsoCtx
from kelso.lib.net import net_view
from kelso.lib.spec import AppSpec
from kelso.lib.util import fmt_size
from kelso.operations.config import decide_network

VERDICTS = {"allow": "allow", "deny": "deny", "forget": None}
PAST = {"allow": "allowed", "deny": "denied", "forget": "forgot"}


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "net",
    help="Show what an app behind kproxy reaches, and allow or deny domains",
    description=(
      "With no action, shows the app's network mode, the domains it is waiting "
      "on, and its traffic by domain. A decision covers the domain and its "
      "subdomains, is kept across loads, and applies to a running app at once."
    ),
  )
  parser.add_argument("app", metavar="APP", help="App ID of a loaded app")
  parser.add_argument("action", nargs="?", choices=sorted(VERDICTS))
  parser.add_argument("domain", nargs="?", metavar="DOMAIN")
  parser.set_defaults(func=run)


def run(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  app = ctx.resolve_app_id(args.app)
  if (args.action is None) != (args.domain is None):
    raise ValueError(
      f"Give both an action and a domain: kelso net {app} allow tmdb.org"
    )
  if args.action:
    with cli_action(ctx, "net", app=app):
      [name] = decide_network(ctx, app, {args.domain: VERDICTS[args.action]})
    print(f"{PAST[args.action]} {name} and its subdomains")
    return
  with ctx.locked(f"net {app}", app):
    _show(ctx.require_loaded_spec(app), ctx)


def _show(spec: AppSpec, ctx: KelsoCtx) -> None:
  for item in access_card(spec, ctx):
    if item.category != "Outbound":
      continue
    print(item.summary if item.level != "danger" else f"[DANGER] {item.summary}")
    for detail in item.details:
      print(f"  {detail}")

  view = net_view(spec, ctx)
  rows = view["rows"]
  if not view["proxied"]:
    print(
      f"\nNot behind kproxy, so nothing is counted. To see what it reaches: "
      f"kelso config {spec.app} network.mode=watch"
    )
    if any(row["verdict"] for row in rows):
      print("\nYour decisions apply once it is:")
      print(_table(rows))
    return

  if view["source"] != "live":
    print(f"\nNot running: kelso start {spec.app}")
    if view["source"] == "last_run":
      print("\nTraffic in its last run:")
      print(_table(rows))
      _other_denied_note(rows)
      if previous := view["waiting_at_stop"]:
        print(f"Still waiting when it stopped: {', '.join(previous)}")
      _suggestions(spec, rows, view["network_mode"])
    return

  waiting = [row for row in rows if row["waiting"]]
  if waiting:
    print("\nWaiting for you (each connection is held up to 60s):")
    hosts = [(row["domain"], ", ".join(row["hosts"])) for row in waiting]
    print(tabulate(hosts, headers=["DOMAIN", "HOSTS"], tablefmt="simple"))
    print(f"Decide with: kelso net {spec.app} allow|deny {waiting[0]['domain']}")
  print("\nTraffic since kproxy started:")
  print(_table(rows))
  _other_denied_note(rows)


def _other_denied_note(rows: list[dict[str, Any]]) -> None:
  if any(r["domain"] == "other_denied" for r in rows):
    print(
      "other_denied counts invalid or missing host names, IP addresses, "
      "and denied or timed-out domains beyond the 1,000-domain cap."
    )


def _suggestions(spec: AppSpec, rows: list[dict[str, Any]], mode: str) -> None:
  unlisted = [r["domain"] for r in rows if r["allowed"] and not r["listed"]]
  if unlisted:
    print("Reached but not in the manifest; to list them, add to [connections]:")
    for domain in unlisted:
      name = domain.split(".")[0].replace("-", "_")
      print(f'{name} = {{ kind = "web", hosts = ["{domain}"] }}')
  if mode == "restrict":
    print(
      "In restrict, a name not listed fails at its DNS lookup and isn't counted. "
      f"To see those: kelso config {spec.app} network.mode=watch"
    )


def _table(domains: list[dict[str, Any]]) -> str:
  rows = [
    (
      row["domain"],
      _rule(row),
      row["conns"],
      row["refused"],
      fmt_size(row["bytes_in"]),
      fmt_size(row["bytes_out"]),
      row["last_seen"][:19].replace("T", " ") or "-",
    )
    for row in domains
  ]
  if not rows:
    return "(nothing yet)"
  return tabulate(
    rows,
    headers=["DOMAIN", "RULE", "CONNS", "REFUSED", "IN", "OUT", "LAST SEEN (UTC)"],
    tablefmt="simple",
    disable_numparse=True,
  )


def _rule(row: Mapping[str, Any]) -> str:
  if row["verdict"]:
    return f"{PAST[row['verdict']]} by you"
  return f"listed ({row['listed']})" if row["listed"] else "-"
