from kelso.lib.app_config import unset_config, unset_refusal
from kelso.lib.configflow import ConfigResponse
from kelso.lib.configflow.app import (
  BACKUP_PREFIX,
  NETWORK_FIELD,
  ROUTE_PREFIX,
  VOLUME_PREFIX,
  app_config_request,
  changed_values,
)
from kelso.lib.kelso import KelsoCtx
from kelso.lib.spec import AppSpec
from kelso.operations.load import apply_config_sets, assign_route, bind, set_network


def apply_app_config(
  spec: AppSpec, response: ConfigResponse, ctx: KelsoCtx, *, pin: bool = False
) -> list[str]:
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
