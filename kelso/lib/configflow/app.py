from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from kelso.lib.app_config import (
  ConfigSource,
  ResolvedValue,
  resolve_config,
  resolved_network_mode,
  unset_refusal,
)
from kelso.lib.backup import BULK, volume_backup
from kelso.lib.config import NONE_GATEWAY_PROVIDER_TAG, format_gateway_providers
from kelso.lib.configflow import ConfigField, ConfigRequest, ConfigResponse
from kelso.lib.manifest import NETWORK_MODES
from kelso.lib.options import APP_OPTIONS
from kelso.lib.spec import PRIMARY_ROUTE_NAME, AppSpec
from kelso.lib.util import PUBLIC_ROUTE_SCHEME

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx
  from kelso.lib.store import AppStateReader

VOLUME_PREFIX = "volume."
ROUTE_PREFIX = "route."
BACKUP_PREFIX = "backup."
BACKUP_CHOICES = ("on", "off")
NETWORK_FIELD = "network.mode"


def config_fields(
  spec: AppSpec, values: Mapping[str, ResolvedValue]
) -> list[ConfigField]:
  fields = []
  for name, resolved in values.items():
    config = resolved.config
    option = APP_OPTIONS.get(name)
    fields.append(
      ConfigField(
        name=name,
        value=resolved.value if resolved.stored and not config.secret else None,
        default=config.default if config.has_default() else None,
        secret=config.secret,
        secret_set=config.secret and resolved.stored,
        desc=config.desc,
        section=config.section,
        required=not (config.secret and config.default is not None),
        choices=option.choices if option else None,
        labels=option.labels if option else (),
        source=resolved.source,
        can_unset=(resolved.stored or resolved.problem is not None)
        and unset_refusal(spec, name) is None,
      )
    )
  return fields


def _bind_fields(
  spec: AppSpec, ctx: KelsoCtx, store: AppStateReader | None
) -> list[ConfigField]:
  binds = store.list_binds() if store else {}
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


def _route_fields(
  spec: AppSpec, ctx: KelsoCtx, store: AppStateReader | None, app_subdomain: str | None
) -> list[ConfigField]:
  assignments = store.list_route_assignments() if store else {}
  tags = tuple(
    tag
    for tag in sorted(ctx.config.gateway_providers)
    if tag != NONE_GATEWAY_PROVIDER_TAG
  )
  return [
    ConfigField(
      name=f"{ROUTE_PREFIX}{name}",
      value=None if picked is None else format_gateway_providers(picked),
      desc=route.desc + (" (admin: not published by default)" if route.admin else ""),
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


def _backup_fields(spec: AppSpec, store: AppStateReader | None) -> list[ConfigField]:
  on = store.backed_up_bulk() if store else set()
  return [
    ConfigField(
      name=f"{BACKUP_PREFIX}{name}",
      value="on" if volume_backup(volume.kind, name, on).included else "off",
      desc=f"Back up {name}" + (f": {volume.desc}" if volume.desc else ""),
      required=False,
      choices=BACKUP_CHOICES,
    )
    for name, volume in spec.volumes.items()
    if volume.kind == BULK
  ]


def network_field(spec: AppSpec, store: AppStateReader | None) -> ConfigField:
  host = spec.network_mode == "host"
  return ConfigField(
    name=NETWORK_FIELD,
    value=resolved_network_mode(spec, store),
    default=spec.network_mode,
    desc=f"Override the manifest's network mode, {spec.network_mode}",
    section="option",
    required=False,
    choices=("host",) if host else tuple(m for m in NETWORK_MODES if m != "host"),
  )


def app_config_request(spec: AppSpec, ctx: KelsoCtx) -> ConfigRequest:
  store = ctx.existing_app_store(spec.app)
  values = resolve_config(spec, store)
  return ConfigRequest(
    title=str(spec.app),
    fields=(
      *config_fields(spec, values),
      *_bind_fields(spec, ctx, store),
      *_route_fields(spec, ctx, store, values["subdomain"].value),
      *(_backup_fields(spec, store) if ctx.dev_source(spec.app) is None else []),
      network_field(spec, store),
    ),
    note=spec.description,
    config_title="App config",
  )


# With `pin`, a config value counts unless the operator already set it.
def changed_values(
  request: ConfigRequest, response: ConfigResponse, pin: bool = False
) -> list[tuple[str, str]]:
  errors = request.validate(response.values)
  if errors:
    raise ValueError("; ".join(errors))
  return [
    (name, value)
    for name, value in response.values.items()
    if _changes(request.by_name[name], value, pin)
  ]


def _changes(field: ConfigField, value: str, pin: bool) -> bool:
  if pin and field.source:
    return field.source != ConfigSource.SET or field.value != value
  shown = field.default if field.value is None else field.value
  return value != shown
