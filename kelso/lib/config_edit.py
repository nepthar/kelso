from __future__ import annotations

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import tomlkit
from tomlkit import TOMLDocument

from kelso.lib.config import load_config_file
from kelso.lib.repo import LOCAL_REPO
from kelso.lib.util import validate_identifier

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx


@contextmanager
def edit_config(ctx: KelsoCtx) -> Generator[TOMLDocument]:
  path = ctx.config.config_path
  document = tomlkit.parse(path.read_text())
  yield document
  _commit(path, tomlkit.dumps(document).rstrip("\n") + "\n")


def _commit(path: Path, text: str) -> None:
  incoming = path.with_name(f".{path.name}.incoming")
  incoming.write_text(text)
  try:
    load_config_file(incoming)
  except (ValueError, RuntimeError) as e:
    incoming.unlink(missing_ok=True)
    raise ValueError(f"Refusing to write {path}: the result is not valid.\n{e}") from e
  os.replace(incoming, path)


def entry_table(**items):
  table = tomlkit.table()
  for key, value in items.items():
    table[key] = value
  table.add(tomlkit.nl())
  return table


def host_volumes(document: TOMLDocument):
  if "host_volume" not in document:
    document["host_volume"] = tomlkit.table(is_super_table=True)
  return document["host_volume"]


def _repos(document: TOMLDocument):
  if "repo" not in document:
    document["repo"] = tomlkit.table(is_super_table=True)
  return document["repo"]


def add_repo(ctx: KelsoCtx, name: str, *, path: str = "", url: str = "") -> None:
  validate_identifier(name)
  if bool(path) == bool(url):
    raise ValueError("A repo needs exactly one of a local path or a github:// url")
  if name == LOCAL_REPO:
    raise ValueError(
      f"{LOCAL_REPO!r} is the built-in repo at {ctx.config.repos_root / LOCAL_REPO}; "
      f"give this one another name."
    )
  with edit_config(ctx) as document:
    repos = _repos(document)
    if name in repos:
      raise ValueError(
        f"Repo {name!r} already exists in {ctx.config.config_path}. Add this one "
        f"under a different name, or remove that one with "
        f"`kelso repo remove {name}`."
      )
    repos[name] = entry_table(path=path) if path else entry_table(url=url)


def remove_repo(ctx: KelsoCtx, name: str) -> None:
  with edit_config(ctx) as document:
    repos = document.get("repo") or {}
    if name not in repos:
      raise ValueError(f"Repo {name!r} is not in {ctx.config.config_path}")
    del repos[name]


def _gateway_providers(document: TOMLDocument):
  if "gateway_provider" not in document:
    document["gateway_provider"] = tomlkit.table(is_super_table=True)
  return document["gateway_provider"]


def set_gateway_provider(
  ctx: KelsoCtx, tag: str, *, kind: str, domain: str, args: dict[str, str]
) -> None:
  validate_identifier(tag)
  with edit_config(ctx) as document:
    providers = _gateway_providers(document)
    if args:
      table = tomlkit.table()
      table["kind"] = kind
      table["domain"] = domain
      # The args table is written last, so it carries the blank line.
      table["args"] = entry_table(**args)
    else:
      table = entry_table(kind=kind, domain=domain)
    providers[tag] = table


def set_route_address(ctx: KelsoCtx, address: str) -> None:
  if not address:
    raise ValueError("route_address cannot be empty")
  with edit_config(ctx) as document:
    document["route_address"] = address
