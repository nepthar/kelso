from __future__ import annotations

from dataclasses import dataclass, field

from kelso.lib.app_config import ConfigSource

DEFAULT_SUFFIX = " (default)"


@dataclass(frozen=True)
class ConfigField:
  name: str
  # The value on file, or None when it follows the default. Never a secret's
  # plaintext.
  value: str | None = None
  default: str | None = None
  secret: bool = False
  # Secrets never carry their value, so "is it set" has to be said separately.
  secret_set: bool = False
  desc: str = ""
  # "config", "advanced", "option" (an app option) or "route". Front ends group
  # by it.
  section: str = "config"
  required: bool = True
  # None for free text. Otherwise the value must be one of these; an empty tuple
  # means "pick one" with nothing defined to pick from yet.
  choices: tuple[str, ...] | None = None
  # With choices: what a front end shows for each, in the same order. Empty
  # shows the choices themselves.
  labels: tuple[str, ...] = ()
  # With choices: the value is one or more of them, comma-separated, in order.
  multi: bool = False
  # With multi: the value that means none of them were picked. It is not one of
  # the choices; a front end sends it when every choice is deselected.
  empty_value: str | None = None
  # With multi: what being picked first means, when order matters. A front end
  # marks the first pick as the primary and says this beside it.
  primary_desc: str = ""
  # With multi: the URL each choice would publish this at, in the same order.
  choice_urls: tuple[str, ...] = ()
  # An app config value's ConfigSource: who chose the value it has.
  source: str = ""
  # Whether it can be unset, back to the manifest's default.
  can_unset: bool = False

  def picked(self, value: str) -> list[str]:
    if not self.multi:
      return [value]
    if value == self.empty_value:
      return []
    return [item.strip() for item in value.split(",")]

  @property
  def is_set(self) -> bool:
    return self.secret_set if self.secret else self.value is not None

  def display(self) -> str:
    if self.secret:
      if self.secret_set:
        return "(set)"
      if self.source == ConfigSource.MISSING and not self.required:
        return "(generated at load)"
      return "(not set)"
    if self.value is not None:
      return self.value
    if self.default is not None:
      return f"{self.default}{DEFAULT_SUFFIX}"
    return "(required)" if self.required else "(unset)"


@dataclass(frozen=True)
class ConfigRequest:
  title: str
  fields: tuple[ConfigField, ...] = ()
  note: str = ""
  # What to call the "config" section; the others have fixed names.
  config_title: str = "Configuration"

  def groups(self) -> list[tuple[str, tuple[ConfigField, ...]]]:
    titles = {
      "config": self.config_title,
      "advanced": "Advanced config",
      "option": "App options",
      "route": "Routes",
    }
    return [
      (title, fields)
      for section, title in titles.items()
      if (fields := tuple(f for f in self.fields if f.section == section))
    ]

  def field(self, name: str) -> ConfigField | None:
    for entry in self.fields:
      if entry.name == name:
        return entry
    return None

  def missing(self) -> list[str]:
    return [
      f.name for f in self.fields if f.required and not f.is_set and f.default is None
    ]

  def validate(self, values: dict[str, str]) -> list[str]:
    errors = []
    for name, value in values.items():
      entry = self.field(name)
      if entry is None:
        errors.append(f"{self.title}: no config named {name!r}")
      elif not value:
        errors.append(f"{self.title}: {name} cannot be empty")
      elif entry.choices is not None and any(
        item not in entry.choices for item in entry.picked(value)
      ):
        known = ", ".join(entry.choices) or "(none defined)"
        some = "one or more (comma-separated)" if entry.multi else "one"
        alone = f", or {entry.empty_value} alone" if entry.empty_value else ""
        errors.append(f"{self.title}: {name} must be {some} of: {known}{alone}")
    return errors

  def response(self, values: dict[str, str]) -> ConfigResponse:
    errors = self.validate(values)
    if errors:
      raise ValueError("; ".join(errors))
    return ConfigResponse(values=dict(values))


@dataclass(frozen=True)
class ConfigResponse:
  values: dict[str, str] = field(default_factory=dict)
  unset: tuple[str, ...] = ()


def request_from_view(view: dict) -> ConfigRequest:
  fields = tuple(
    ConfigField(
      **{
        **entry,
        "choices": None if entry["choices"] is None else tuple(entry["choices"]),
        "labels": tuple(entry["labels"]),
        "choice_urls": tuple(entry["choice_urls"]),
      }
    )
    for entry in view["fields"]
  )
  return ConfigRequest(view["title"], fields, view["note"], view["config_title"])


EMPTY_CONFIG_RESPONSE = ConfigResponse(values=dict())
