import argparse
import json
import sys
import unicodedata
from contextlib import contextmanager
from typing import Any

from tabulate import tabulate

from kelso.cli.action import cli_action
from kelso.cli.confirm import Refused, confirm
from kelso.lib.gateways import KelsoGatewayProvider, get_gateway_provider
from kelso.lib.gateways.base import GatewayProviderRefused
from kelso.lib.kelso import KelsoCtx

LASTS = ("1h", "24h", "7d", "forever")


def register(subparsers) -> None:
  parser = subparsers.add_parser(
    "gateway", help="Live requests and blocking rules on a kelso-gw gateway"
  )
  parser.set_defaults(func=lambda args, ctx: parser.print_help())
  sub = parser.add_subparsers(dest="gateway_command")

  requests = _command(sub, "requests", "Recent requests the gateway answered")
  requests.add_argument("--host", help="Only requests to this host name")
  requests.add_argument("--address", help="Only requests from this client address")
  requests.add_argument(
    "--blocked", action="store_true", help="Only requests a rule blocked"
  )
  requests.add_argument("--limit", type=int, help="At most N requests, the newest")
  requests.set_defaults(func=run_requests)

  rules = _command(sub, "rules", "Active blocking rules")
  rules.add_argument("--all", action="store_true", help="Recently ended rules too")
  rules.set_defaults(func=run_rules)

  preview = _command(
    sub, "preview", "What a rule would have blocked among recent requests"
  )
  _conditions(preview)
  preview.set_defaults(func=run_preview)

  block = _command(sub, "block", "Block matching requests from the internet")
  _conditions(block)
  block.add_argument(
    "--for",
    dest="lasts",
    choices=LASTS,
    default="1h",
    help="How long the rule lasts (default: 1h)",
  )
  block.add_argument("--note", default="", help="Why, for whoever reads the rule")
  block.add_argument("-y", "--yes", action="store_true", help="Skip confirmation")
  block.set_defaults(func=run_block)

  unblock = _command(sub, "unblock", "End a blocking rule")
  unblock.add_argument("rule_id", help="The rule's id, from `kelso gateway rules`")
  unblock.set_defaults(func=run_unblock)


def _command(sub, name: str, help: str) -> argparse.ArgumentParser:
  parser = sub.add_parser(name, help=help)
  parser.add_argument(
    "--provider",
    "-p",
    help="Gateway provider tag (default: the one of kind kelso_gw)",
  )
  parser.add_argument("--json", action="store_true", help="Print the API's JSON")
  return parser


def _conditions(parser: argparse.ArgumentParser) -> None:
  group = parser.add_argument_group(
    "conditions", "Every condition given must hold; give at least one"
  )
  group.add_argument(
    "--address",
    action="append",
    default=[],
    help="Client address or CIDR, from the internet (repeatable: any of them)",
  )
  group.add_argument(
    "--host", action="append", default=[], help="Host name (repeatable: any of them)"
  )
  group.add_argument(
    "--method",
    action="append",
    default=[],
    help="HTTP method (repeatable: any of them)",
  )
  path = group.add_mutually_exclusive_group()
  path.add_argument(
    "--path", help="The path, exactly, without the query (decoded, any case)"
  )
  path.add_argument(
    "--path-prefix", help="Paths starting with this (decoded, any case)"
  )
  group.add_argument("--user-agent", help="User agents containing this, in any case")


def _when(args: argparse.Namespace) -> dict[str, Any]:
  when: dict[str, Any] = {}
  if args.address:
    when["addresses"] = args.address
  if args.host:
    when["hosts"] = [host.lower() for host in args.host]
  if args.method:
    when["methods"] = [method.upper() for method in args.method]
  if args.path or args.path_prefix:
    when["path"] = args.path or args.path_prefix
    when["path_is"] = "exact" if args.path else "prefix"
  if args.user_agent:
    when["user_agent"] = args.user_agent
  if not when:
    raise Refused(
      "Give at least one condition: --address, --host, --method, --path, "
      "--path-prefix or --user-agent"
    )
  return when


# A kelso_gw_remote provider's token has its host's address, and such a token
# may only add routes.
def _provider(ctx: KelsoCtx, tag: str | None) -> KelsoGatewayProvider:
  if tag:
    provider = get_gateway_provider(ctx, tag)
    if type(provider) is not KelsoGatewayProvider:
      raise ValueError(
        f"Gateway provider {tag!r} is not a kelso-gw gateway on this host; "
        f"`kelso gateway` works only with kind {KelsoGatewayProvider.KIND}"
      )
    return provider
  fits = sorted(
    t
    for t, conf in ctx.config.gateway_providers.items()
    if conf.kind == KelsoGatewayProvider.KIND
  )
  if ctx.config.default_gateway_provider in fits:
    fits = [ctx.config.default_gateway_provider]
  if len(fits) != 1:
    found = f"several: {', '.join(fits)}" if fits else "none"
    raise ValueError(
      f"Pass --provider TAG to pick a kelso-gw gateway provider; found {found}"
    )
  return _provider(ctx, fits[0])


def _print_json(data: dict[str, Any]) -> None:
  print(json.dumps(data, indent=2))


# What a visitor sent, safe for a terminal: control and format characters,
# such as C1 escapes and bidi overrides, shown as \uXXXX.
def _plain(text: Any) -> str:
  return "".join(
    f"\\u{ord(c):04x}" if unicodedata.category(c) in ("Cc", "Cf") else c
    for c in str(text)
  )


def _time(value: str | None) -> str:
  return value[:19].replace("T", " ") if value else "-"


def _requests_table(entries: list[dict[str, Any]]) -> str:
  rows = [
    (
      _time(e["time"]),
      e["client"] or (f"peer {e['peer']}" if e.get("peer") else "-"),
      _plain(e.get("source") or e.get("via") or "-"),
      _plain(e["host"]),
      _plain(e["method"]),
      _plain(e["path"]),
      _plain(e.get("refusal") or e["status"]),
      e.get("rule") or "",
    )
    for e in entries
  ]
  headers = ["TIME (UTC)", "CLIENT", "VIA", "HOST", "METHOD", "PATH", "STATUS", "RULE"]
  return tabulate(rows, headers=headers, tablefmt="simple")


# Input the gateway refuses exits 2, as one refused here does.
@contextmanager
def _refusals():
  try:
    yield
  except GatewayProviderRefused as e:
    raise Refused(str(e)) from e


@_refusals()
def run_requests(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  if args.limit is not None and not 1 <= args.limit <= 1000:
    raise Refused("--limit must be between 1 and 1000.")
  data = _provider(ctx, args.provider).recent_requests(
    host=args.host,
    address=args.address,
    blocked=1 if args.blocked else None,
    limit=args.limit,
  )
  if args.json:
    _print_json(data)
  elif data["requests"]:
    print(_requests_table(data["requests"]))
  else:
    print("No requests")


def run_rules(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  rules = _provider(ctx, args.provider).rules()["rules"]
  if not args.all:
    rules = [r for r in rules if r["state"] == "active"]
  if args.json:
    _print_json({"rules": rules})
    return
  if not rules:
    print("No active rules" + ("" if args.all else "; --all shows ended ones"))
    return
  rows = [
    (
      r["id"],
      _plain(r["summary"]),
      _until(r),
      "not sent" if r["taken"] is False else r["hits"],
    )
    for r in rules
  ]
  headers = ["ID", "RULE", "UNTIL", "BLOCKED"]
  print(tabulate(rows, headers=headers, tablefmt="simple"))


def _until(rule: dict[str, Any]) -> str:
  if rule["state"] == "ended":
    return f"ended {_time(rule['ended_at'])} by {rule['ended_by']}"
  if rule["state"] == "expired":
    return f"expired {_time(rule['expires_at'])}"
  return _time(rule["expires_at"]) if rule["expires_at"] else "until ended"


def _describe_preview(preview: dict[str, Any], *, file=None) -> None:
  print(_plain(preview["summary"]), file=file)
  if preview["hint"]:
    print(_plain(preview["hint"]), file=file)
  since = f" since {_time(preview['oldest'])}" if preview["oldest"] else ""
  print(
    f"Of {preview['examined']} recent requests from the internet{since}, it "
    f"matches {preview['matched']} from {preview['addresses']} addresses; "
    f"{preview['answered']} of them were answered.",
    file=file,
  )
  if preview["sample"]:
    print(_requests_table(preview["sample"]), file=file)


@_refusals()
def run_preview(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  preview = _provider(ctx, args.provider).preview_rule(_when(args))
  if args.json:
    _print_json(preview)
  else:
    _describe_preview(preview)


@_refusals()
def run_block(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  when = _when(args)
  provider = _provider(ctx, args.provider)
  if not args.yes:
    out = sys.stderr if args.json else None
    _describe_preview(provider.preview_rule(when), file=out)
    if not confirm(f"Block these requests for {args.lasts}?"):
      print("Nothing blocked.", file=out)
      return
  with cli_action(ctx, "gateway-block"):
    rule = provider.add_rule(when, args.note, args.lasts)
    if args.json:
      _print_json(rule)
    else:
      print(f"Blocked as {rule['id']}: {_plain(rule['summary'])}")
      print(f"End it with `kelso gateway unblock {rule['id']}`.")
    _stored_but(rule, "blocks nothing yet")


def run_unblock(args: argparse.Namespace, ctx: KelsoCtx) -> None:
  with cli_action(ctx, "gateway-unblock"):
    rule = _provider(ctx, args.provider).end_rule(args.rule_id)
    if args.json:
      _print_json(rule)
    else:
      print(f"Ended {rule['id']}: {_plain(rule['summary'])}")
    _stored_but(rule, "may still block")


def _stored_but(rule: dict[str, Any], effect: str) -> None:
  if problem := rule.get("problem"):
    raise RuntimeError(f"The gateway stored {rule['id']}, but it {effect}: {problem}")
