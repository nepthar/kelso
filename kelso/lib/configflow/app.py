from __future__ import annotations

from typing import TYPE_CHECKING

from kelso.lib.app_config import (
  ConfigSource,
  resolve_config,
  unset_config,
  unset_refusal,
)
from kelso.lib.config import NONE_GATEWAY_PROVIDER_TAG, format_gateway_providers
from kelso.lib.configflow import ConfigField, ConfigRequest, ConfigResponse
from kelso.lib.manifest import NETWORK_MODES
from kelso.lib.options import APP_OPTIONS
from kelso.lib.run_layout import resolved_subdomain
from kelso.lib.spec import PRIMARY_ROUTE_NAME, AppSpec
from kelso.lib.util import PUBLIC_ROUTE_SCHEME

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx
  from kelso.lib.store import AppStore

VOLUME_PREFIX = "volume."
ROUTE_PREFIX = "route."
BACKUP_PREFIX = "backup."
BACKUP_CHOICES = ("on", "off")
NETWORK_FIELD = "network.mode"


def config_fields(spec: AppSpec, store: AppStore | None) -> list[ConfigField]:
  fields = []
  for name, resolved in resolve_config(spec, store).items():
    config = resolved.config
    option = APP_OPTIONS.get(name)
    fields.append(
      ConfigField(
        name=name,
        value=resolved.value if resolved.stored and not config.secret else None,
        default=config.default if config.has_default() else None,
        secret=config.secret,
        secret_set=config.secret and resolved.stored,
        desc=config.desc or "",
        section=config.section,
        # A secret's default is a generator kelso runs at load, so nobody
        # has to supply it.
        required=not (config.secret and config.default is not None),
        choices=option.choices if option else None,
        labels=option.labels if option else (),
        source=str(resolved.source),
        can_unset=bool(resolved.stored or resolved.problem)
        and unset_refusal(spec, name) is None,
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
  tags = tuple(
    tag
    for tag in sorted(ctx.config.gateway_providers)
    if tag != NONE_GATEWAY_PROVIDER_TAG
  )
  app_subdomain = resolved_subdomain(spec, ctx)
  return [
    ConfigField(
      name=f"{ROUTE_PREFIX}{name}",
      value=None if picked is None else format_gateway_providers(picked),
      desc=route.desc + (" (admin: not published by default)" if route.admin else ""),
      # Unassigned is a valid state: the route stays on its host port.
      required=False,
      section="route",
      choices=tags,
      multi=True,
      empty_value=NONE_GATEWAY_PROVIDER_TAG,
      primary_desc=_primary_route_desc(name),
      choice_urls=tuple(
        f"{PUBLIC_ROUTE_SCHEME}://{route.subdomain(app_subdomain)}."
        f"{ctx.config.provider_domain(tag)}"
        for tag in tags
      )
      if app_subdomain
      else (),
    )
    for name, route in spec.routes.items()
    for picked in [assignments.get(name)]
  ]


def _primary_route_desc(route_name: str) -> str:
  given = f"${{routes.{route_name}}}"
  if route_name == PRIMARY_ROUTE_NAME:
    given += " and ${klso.domain}"
  return f"Primary route: passed to the app as {given}"


def _backup_fields(spec: AppSpec, ctx: KelsoCtx) -> list[ConfigField]:
  on = ctx.app_store(spec.app).backed_up_bulk()
  return [
    ConfigField(
      name=f"{BACKUP_PREFIX}{name}",
      value="on" if name in on else "off",
      desc=f"Back up {name}" + (f": {volume.desc}" if volume.desc else ""),
      required=False,
      choices=BACKUP_CHOICES,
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


def apply_app_config(
  spec: AppSpec, response: ConfigResponse, ctx: KelsoCtx, *, pin: bool = False
) -> list[str]:
  """Apply `response`; `pin` stores each config value it names as the operator's."""
  from kelso.lib.lifecycle import apply_config_sets, assign_route, bind, set_network

  store = ctx.app_store(spec.app)
  for name in response.unset:
    if refusal := unset_refusal(spec, name):
      raise ValueError(refusal)
  changed = [
    (name, value)
    for name, value in changed_values(app_config_request(spec, ctx), response, pin)
    if name not in response.unset
  ]
  apply_config_sets(spec, [(n, v) for n, v in changed if "." not in n], store)
  unset = [name for name in response.unset if unset_config(spec, store, name)]
  for name, value in changed:
    if name.startswith(VOLUME_PREFIX):
      bind(spec, name.removeprefix(VOLUME_PREFIX), value, ctx)
    elif name.startswith(ROUTE_PREFIX):
      assign_route(spec, name.removeprefix(ROUTE_PREFIX), value, ctx)
    elif name.startswith(BACKUP_PREFIX):
      volume = name.removeprefix(BACKUP_PREFIX)
      store.set_backup_bulk(volume, value == "on")
    elif name == NETWORK_FIELD:
      set_network(spec, value, store)
  return [name for name, _ in changed] + unset


def changed_values(
  request: ConfigRequest, response: ConfigResponse, pin: bool = False
) -> list[tuple[str, str]]:
  """The response's values that change what's stored; raises if any is invalid.

  A form sends back every value it shows, so one equal to what it showed is no
  change. With `pin`, a config value counts unless the operator already set it.
  """
  errors = request.validate(response.values)
  if errors:
    raise ValueError("; ".join(errors))
  return [
    (name, value)
    for name, value in response.values.items()
    if _changes(request.field(name), value, pin)
  ]


def _changes(field: ConfigField, value: str, pin: bool) -> bool:
  if pin and field.source:
    return field.source != ConfigSource.SET or field.value != value
  shown = field.default if field.value is None else field.value
  return value != shown
