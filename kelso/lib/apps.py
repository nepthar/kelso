from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING

from kelso.lib.util import validate_identifier

if TYPE_CHECKING:
  from kelso.lib.kelso import KelsoCtx

logger = logging.getLogger("kelso.apps")


class AppID(str):
  def __new__(cls, value: str | AppID) -> AppID:
    match value:
      case AppID():
        return value
    for part in value.split("."):
      validate_identifier(part)
    return super().__new__(cls, value)

  @property
  def parts(self) -> tuple[str, ...]:
    return tuple(self.split("."))

  @property
  def stem(self) -> str:
    return self.parts[-1]


def record_app_status(verb: str, app_id: AppID, ctx: KelsoCtx, **meta: str) -> None:
  ctx.activity_log.write(
    f"apps/{app_id}/status", json.dumps({"verb": verb, **meta}, separators=(",", ":"))
  )


def _verb(value: str) -> str:
  return json.loads(value)["verb"]


def read_app_status(app_id: AppID, ctx: KelsoCtx) -> str | None:
  entry = ctx.activity_log.read(f"apps/{app_id}/status")
  return _verb(entry.value) if entry else None


def read_app_statuses(ctx: KelsoCtx) -> dict[str, tuple[datetime, str]]:
  actions: dict[str, tuple[datetime, str]] = {}
  for key, entry in ctx.activity_log.scan(prefix="apps/", suffix="/status").items():
    app_id = key.removeprefix("apps/").removesuffix("/status")
    if app_id:
      actions[app_id] = (entry.datetime, _verb(entry.value))
  return actions
