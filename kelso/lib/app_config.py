"""An app's config values: its manifest's defaults with what is stored laid over.

`resolve_value` is the one place a config value is worked out; everything that
reads an app's config, from compose to the web UI, asks it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from cryptography.fernet import InvalidToken

from kelso.lib.options import validate_option

if TYPE_CHECKING:
  from kelso.lib.spec import AppConfig, AppSpec
  from kelso.lib.store import AppStore


class ConfigSource(StrEnum):
  DEFAULT = "default"
  SET = "set"
  GENERATED = "generated"
  # A subdomain kelso keeps while the app's routes are published, so a new
  # default in the manifest does not move them.
  PUBLISHED = "published"
  # No value: required and not set, or a secret not generated yet.
  MISSING = "missing"


@dataclass(frozen=True)
class ResolvedValue:
  config: AppConfig
  # None when there is none, or a stored secret cannot be decrypted.
  value: str | None
  source: ConfigSource
  # Why a stored value was passed over, if one was: start refuses until it is
  # set again or unset.
  problem: str | None = None
  # The stored secret could not be decrypted: load refuses, as well as start.
  unreadable: bool = False

  @property
  def stored(self) -> bool:
    return self.source in (
      ConfigSource.SET,
      ConfigSource.GENERATED,
      ConfigSource.PUBLISHED,
    )


def resolve_value(spec: AppSpec, store: AppStore | None, name: str) -> ResolvedValue:
  """Config `name` of `spec`'s app; `store` None reads the manifest alone."""
  config = spec.config[name]
  try:
    entry = store.stored_config(name) if store is not None else None
  except InvalidToken:
    problem = (
      f"config {name} could not be decrypted: it was encrypted under another "
      f"key. Set it again with `kelso config {spec.app} {name}=-`"
    )
    return ResolvedValue(config, None, ConfigSource.SET, problem, unreadable=True)
  except ValueError as error:
    problem = f"config {name} could not be decrypted. {error}"
    return ResolvedValue(config, None, ConfigSource.SET, problem, unreadable=True)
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
      return ResolvedValue(config, entry.value, entry.source or ConfigSource.SET)
  if config.has_default() or config.optional_secret:
    return ResolvedValue(config, config.default, ConfigSource.DEFAULT, problem)
  return ResolvedValue(config, None, ConfigSource.MISSING, problem)


def resolve_config(spec: AppSpec, store: AppStore | None) -> dict[str, ResolvedValue]:
  return {name: resolve_value(spec, store, name) for name in spec.config}


def _option_problem(name: str, value: str) -> str | None:
  try:
    validate_option(name, value)
  except ValueError as error:
    return str(error)
  return None


def unset_refusal(spec: AppSpec, name: str) -> str | None:
  """Why config `name` cannot go back to the manifest's default, if it cannot."""
  config = spec.config.get(name)
  if config is None:
    return (
      f"No config {name} in {spec.app}'s manifest; `kelso config {spec.app}` lists them"
    )
  if config.generated:
    return (
      f"{name} is a secret kelso generated, and its data expects it; unsetting "
      f"it would make a new one. Give a new value with "
      f"`kelso config {spec.app} {name}=-` instead"
    )
  if config.default is None:
    return (
      f"{name} has no default in {spec.app}'s manifest, so the app needs a "
      f"value; set another with `kelso config {spec.app} {name}="
      f"{'-' if config.secret else '<value>'}`"
    )
  return None


def unset_config(spec: AppSpec, store: AppStore, name: str) -> bool:
  """Put `name` back to the manifest's default; whether anything was stored."""
  if refusal := unset_refusal(spec, name):
    raise ValueError(refusal)
  if store.stored_config(name) is None:
    return False
  store.unset_config(name)
  return True
