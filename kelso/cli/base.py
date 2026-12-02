"""What every command module shares: the command table, prompts and refusals."""

import argparse
import sys
from collections.abc import Callable
from getpass import getpass

from tabulate import tabulate

from kelso.lib import recovery

RAW = argparse.RawDescriptionHelpFormatter
PARSER_KEYS = ("description", "epilog", "usage", "formatter_class")
GROUP_KEYS = ("required", "metavar")

# (name, handler or None, arguments, add_parser keywords, add_subparsers
# keywords, parser defaults)
COMMANDS: list[tuple[str, Callable | None, tuple, dict, dict, dict]] = []

SAVE_IT = """\
Your recovery phrase:

{grid}

Save these twelve words in a password manager now. They are the only way to
read this kelso's secrets and backups on another machine: without them a
backup cannot be restored, and nobody can recover them for you."""


class Refused(ValueError):
  pass


def arg(*names: str, **kw) -> tuple[tuple[str, ...], dict]:
  return names, kw


def flag(*names: str, help: str, **kw) -> tuple[tuple[str, ...], dict]:
  return names, {"action": "store_true", "help": help, **kw}


def command(name: str, help: str, *args, **kw) -> Callable:
  """Register the decorated function as a command; "a b" is b under the group a.

  Keywords argparse does not take (activity, mode) become the parser's defaults.
  """
  parser_kw = {key: kw.pop(key) for key in PARSER_KEYS if key in kw}
  group_kw = {key: kw.pop(key) for key in GROUP_KEYS if key in kw}

  def register(handler):
    COMMANDS.append((name, handler, args, {"help": help, **parser_kw}, group_kw, kw))
    return handler

  return register


def group(name: str, help: str, **kw) -> None:
  """A command that only holds others; `required=True` refuses it bare."""
  command(name, help, **kw)(None)


YES = flag("-y", "--yes", help="Skip confirmation")
DANGER = flag(
  "--accept-danger",
  help=(
    "Load although its access card marks something DANGER; the operator "
    "should review it first"
  ),
)


def table(rows, headers=(), **kw) -> str:
  return tabulate(rows, headers=headers, **{"tablefmt": "simple", **kw})


def confirm(question: str, *, flag: str = "--yes") -> bool:
  if not sys.stdin.isatty():
    raise Refused(
      f"{question} There is no terminal to ask on; pass {flag} to go ahead."
    )
  try:
    answer = input(f"{question} [y/N] ")
  except EOFError:
    return False
  return answer.strip().lower() in ("y", "yes")


def parse_kv(raw: str, flag: str) -> tuple[str, str]:
  key, _, value = raw.partition("=")
  if not key or not value:
    raise ValueError(f"{flag} expects KEY=VALUE, got {raw!r}")
  return key, value


def read_secret(name: str) -> str:
  if sys.stdin.isatty():
    return getpass(f"Value for {name} (hidden): ").strip()
  return sys.stdin.read().rstrip("\r\n")


def show_phrase(words: list[str]) -> None:
  # Never through logging: log lines are recorded to the activity log on disk.
  print(SAVE_IT.format(grid=recovery.format_phrase(words)))
  sys.stdout.flush()
