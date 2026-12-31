"""An app's config values: its manifest's defaults with what is stored laid over.

`resolve_value` is the one place a config value is worked out; everything that
reads an app's config asks it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken

from kelso.lib.options import validate_option

if TYPE_CHECKING:
  from kelso.lib.spec import AppConfig, AppSpec
  from kelso.lib.store import AppStateReader, AppStateWriter


class ConfigSource(StrEnum):
  DEFAULT = "default"
  SET = "set"
  GENERATED = "generated"
  # Kept while routes are published, so a new manifest default cannot move them.
  PUBLISHED = "published"
  MISSING = "missing"


@dataclass(frozen=True)
class ResolvedValue:
  config: AppConfig
  # Also None when a stored secret cannot be decrypted.
  value: str | None
  source: ConfigSource
  # Start refuses until this value is set again or unset.
  problem: str | None = None

  @property
  def stored(self) -> bool:
    return self.source in (
      ConfigSource.SET,
      ConfigSource.GENERATED,
      ConfigSource.PUBLISHED,
    )


def resolved_network_mode(spec: AppSpec, store: AppStateReader | None) -> str:
  saved = store.get_network_mode() if store is not None else None
  return saved or spec.network_mode


def resolve_value(
  spec: AppSpec, store: AppStateReader | None, name: str
) -> ResolvedValue:
  config = spec.config[name]
  try:
    entry = store.stored_config(name) if store is not None else None
  except InvalidToken:
    problem = (
      f"config {name} could not be decrypted: it was encrypted under another "
      f"key. Set it again with `kelso config {spec.app} {name}=-`"
    )
    return ResolvedValue(config, None, ConfigSource.SET, problem)
  except ValueError as error:
    problem = f"config {name} could not be decrypted. {error}"
    return ResolvedValue(config, None, ConfigSource.SET, problem)
  problem = None
  if entry is not None:
    if entry.secret != config.secret:
      problem = (
        f"config {name} expected secret={config.secret}, but found "
        f"secret={entry.secret}"
      )
    elif problem := _option_problem(name, entry.value):
      problem = f"config {problem}"
    else:
      return ResolvedValue(config, entry.value, entry.source)
  if config.has_default() or config.optional_secret:
    return ResolvedValue(config, config.default, ConfigSource.DEFAULT, problem)
  return ResolvedValue(config, None, ConfigSource.MISSING, problem)


def resolve_config(
  spec: AppSpec, store: AppStateReader | None
) -> dict[str, ResolvedValue]:
  return {name: resolve_value(spec, store, name) for name in spec.config}


def _option_problem(name: str, value: str) -> str | None:
  try:
    validate_option(name, value)
  except ValueError as error:
    return str(error)
  return None


def unset_refusal(spec: AppSpec, name: str, command: str | None = None) -> str | None:
  command = command or f"kelso config {spec.app}"
  config = spec.config.get(name)
  if config is None:
    return f"No config {name} in {spec.app}'s manifest; `{command}` lists them"
  if config.generator:
    return (
      f"{name} is a secret kelso generated, and its data expects it; unsetting "
      f"it would make a new one. Give a new value with "
      f"`{command} {name}=-` instead"
    )
  if config.default is None:
    return (
      f"{name} has no default in {spec.app}'s manifest, so the app needs a "
      f"value; set another with `{command} {name}="
      f"{'-' if config.secret else '<value>'}`"
    )
  return None


def unset_config(spec: AppSpec, store: AppStateWriter, name: str) -> bool:
  if refusal := unset_refusal(spec, name):
    raise ValueError(refusal)
  if store.stored_config(name) is None:
    return False
  store.unset_config(name)
  return True
