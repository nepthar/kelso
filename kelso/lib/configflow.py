from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from kelso.lib.config import NONE_ROUTE_PROVIDER_TAG, format_route_providers
from kelso.lib.manifest import APP_OPTIONS, NETWORK_MODES
from kelso.lib.run_layout import resolved_subdomain
from kelso.lib.spec import PRIMARY_ROUTE_NAME, AppSpec
from kelso.lib.util import PUBLIC_ROUTE_SCHEME


@dataclass(frozen=True)
class ConfigField:
  name: str
  # The value on file, or None when nothing is set. Never a secret's plaintext.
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
      return "(set)" if self.secret_set else "(not set)"
    if self.value is not None:
      return self.value
    if self.default is not None:
      return f"{self.default} (default)"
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

  def checked(self, values: dict[str, str]) -> dict[str, str]:
    if errors := self.validate(values):
      raise ValueError("; ".join(errors))
    return dict(values)


def request_from_view(view: dict) -> ConfigRequest:
  lists = ("labels", "choice_urls")
  fields = tuple(
    ConfigField(
      **{
        **entry,
        "choices": None if entry["choices"] is None else tuple(entry["choices"]),
        **{key: tuple(entry[key]) for key in lists},
      }
    )
    for entry in view["fields"]
  )
  return ConfigRequest(view["title"], fields, view["note"], view["config_title"])


if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx
  from kelso.lib.store import AppStore

VOLUME_PREFIX = "volume."
ROUTE_PREFIX = "route."
BACKUP_PREFIX = "backup."
NETWORK_FIELD = "network.mode"


def config_fields(spec: AppSpec, store: AppStore) -> list[ConfigField]:
  fields = []
  for name, config in spec.config.items():
    secret, value = store.get_config(name)
    option = APP_OPTIONS.get(name)
    fields.append(
      ConfigField(
        name=name,
        value=None if config.secret else value,
        default=config.default if config.has_default() else None,
        secret=config.secret,
        secret_set=bool(secret) and value is not None,
        desc=config.desc or "",
        section=config.section,
        # A secret's default is a generator kelso runs at load, so nobody
        # has to supply it.
        required=not (config.secret and config.default is not None),
        choices=option.choices if option else None,
        labels=option.labels if option else (),
      )
    )
  return fields


def _bind_fields(spec: AppSpec, ctx: KelsoCtx) -> list[ConfigField]:
  binds = ctx.app_store(spec.app).list_binds()
  return [
    ConfigField(
      name=f"{VOLUME_PREFIX}{name}",
      value=binds.get(name),
      desc=volume.desc or f"Host volume that holds {name}",
      choices=tuple(sorted(ctx.config.host_volumes)),
    )
    for name, volume in spec.volumes.items()
    if volume.kind == "host"
  ]


def _route_fields(spec: AppSpec, ctx: KelsoCtx) -> list[ConfigField]:
  assignments = ctx.app_store(spec.app).list_route_assignments()
  tags = tuple(sorted(set(ctx.config.route_providers) - {NONE_ROUTE_PROVIDER_TAG}))
  app_subdomain = resolved_subdomain(spec, ctx)
  fields = []
  for name, route in spec.routes.items():
    picked = assignments.get(name)
    given = f"${{routes.{name}}}"
    if name == PRIMARY_ROUTE_NAME:
      given += " and ${klso.domain}"
    urls = (
      f"{PUBLIC_ROUTE_SCHEME}://{route.subdomain(app_subdomain)}."
      f"{ctx.config.provider_domain(tag)}"
      for tag in tags
      if app_subdomain
    )
    fields.append(
      ConfigField(
        name=f"{ROUTE_PREFIX}{name}",
        value=None if picked is None else format_route_providers(picked),
        desc=route.desc + (" (admin: not published by default)" if route.admin else ""),
        # Unassigned is a valid state: the route stays on its host port.
        required=False,
        section="route",
        choices=tags,
        multi=True,
        empty_value=NONE_ROUTE_PROVIDER_TAG,
        primary_desc=f"Primary route: passed to the app as {given}",
        choice_urls=tuple(urls),
      )
    )
  return fields


def _backup_fields(spec: AppSpec, ctx: KelsoCtx) -> list[ConfigField]:
  on = ctx.app_store(spec.app).backed_up_bulk()
  return [
    ConfigField(
      name=f"{BACKUP_PREFIX}{name}",
      value="on" if name in on else "off",
      desc=f"Back up {name}" + (f": {volume.desc}" if volume.desc else ""),
      required=False,
      choices=("on", "off"),
    )
    for name, volume in spec.volumes.items()
    if volume.kind == "bulk"
  ]


def network_field(spec: AppSpec, store: AppStore) -> ConfigField:
  host = spec.network_mode == "host"
  return ConfigField(
    name=NETWORK_FIELD,
    value=store.get_network_mode() or spec.network_mode,
    default=spec.network_mode,
    desc=f"Override the manifest's network mode, {spec.network_mode}",
    section="option",
    required=False,
    choices=("host",) if host else tuple(m for m in NETWORK_MODES if m != "host"),
  )


def app_config_request(spec: AppSpec, ctx: KelsoCtx) -> ConfigRequest:
  store = ctx.app_store(spec.app)
  return ConfigRequest(
    title=str(spec.app),
    fields=(
      *config_fields(spec, store),
      *_bind_fields(spec, ctx),
      *_route_fields(spec, ctx),
      *_backup_fields(spec, ctx),
      network_field(spec, store),
    ),
    note=spec.description,
    config_title="App config",
  )


def apply_app_config(spec: AppSpec, values: dict[str, str], ctx: KelsoCtx) -> list[str]:
  from kelso.lib.lifecycle import apply_config_sets, assign_route, bind, set_network

  store = ctx.app_store(spec.app)
  changed = changed_values(app_config_request(spec, ctx), values)
  apply_config_sets(spec, [(n, v) for n, v in changed if "." not in n], store)
  for name, value in changed:
    rest = name.partition(".")[2]
    if name.startswith(VOLUME_PREFIX):
      bind(spec, rest, value, ctx)
    elif name.startswith(ROUTE_PREFIX):
      assign_route(spec, rest, value, ctx)
    elif name.startswith(BACKUP_PREFIX):
      store.set_backup_bulk(rest, value == "on")
    elif name == NETWORK_FIELD:
      set_network(spec, value, store)
  return [name for name, _ in changed]


def changed_values(
  request: ConfigRequest, values: dict[str, str]
) -> list[tuple[str, str]]:
  """The values that change what's stored; raises if any is invalid."""
  # An unset field sent back as its default stays unset, so it keeps following
  # the manifest.
  return [
    (name, value)
    for name, value in request.checked(values).items()
    if (field := request.field(name)).value != value
    and not (field.value is None and value == field.default)
  ]
