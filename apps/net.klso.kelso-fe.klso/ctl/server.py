"""The controller's entrypoint: kelso-fe's rules and the admin pages that make them.

It listens on :8001 in plain http and is kept unpublished until fronted by an
admin listener of its own in kelso-fe that rules never apply to.
"""

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path

import admin
import db
import fe
import uvicorn
import uvloop
import web

log = logging.getLogger("kelso.fe.ctl")
WATCH_SECONDS = 2


@dataclass
class Config:
  data_dir: Path
  socket_path: str = "/run/kelso-fe/control.sock"
  admin_password: str = ""
  instance_id: str = ""
  dev_mode: bool = False

  @classmethod
  def from_env(cls) -> "Config":
    return cls(
      data_dir=Path(os.environ.get("FE_DATA", "/data")),
      socket_path=os.environ.get("FE_CONTROL_SOCKET", "/run/kelso-fe/control.sock"),
      admin_password=os.environ.get("FE_ADMIN_PASSWORD", ""),
      instance_id=os.environ.get("FE_ID", "").strip(),
    )


class Controller:
  """One controller: its store, its kelso-fe, and the admin app."""

  def __init__(self, config: Config, *, fe_transport=None):
    self.config = config
    self.store = db.Store(config.data_dir / "controller.db")
    self.fe = fe.Fe(config.socket_path, fe_transport)
    # The started_at of the kelso-fe that holds our rules; None until one does.
    self.pushed_to: str | None = None
    self._pushing = asyncio.Lock()
    self.web = web.Web(config.instance_id, theme=lambda: self.store.setting("theme"))
    self.admin = admin.build_admin(self)

  async def sync(self, started: str | None) -> bool:
    """Pushes stored rules if `started` differs from the kelso-fe we last pushed to."""
    if not started or started == self.pushed_to:
      return False
    async with self._pushing:
      if started == self.pushed_to:
        return False
      # Once the controller owns IP lists, push conf_allowlist before anything else.
      await self.fe.put_rules(self.store.rules())
      self.pushed_to = started
      log.info("pushed the rules to kelso-fe started_at=%s", started)
      return True

  async def stats(self) -> dict:
    """kelso-fe's stats, once it holds our rules. Raises fe.Down or fe.Refused."""
    try:
      stats = await self.fe.stats()
      if await self.sync(stats.get("started_at")):
        stats = await self.fe.stats()
    except fe.Down:
      async with self._pushing:
        self.pushed_to = None
      raise
    return stats

  async def mutate(self, fn):
    """Runs `fn(rules)` -> `(new_rules, result)` under the push lock, pushes, then keeps.

    Raises fe.Refused (or ValueError from `fn`) and keeps nothing. With kelso-fe
    down the new list is kept anyway, and pushed when kelso-fe answers.
    """
    async with self._pushing:
      new_rules, result = fn(self.store.rules())
      if new_rules is None:
        return result
      try:
        await self.fe.put_rules(new_rules)
      except fe.Down:
        self.pushed_to = None
      self.store.replace(new_rules)
      return result

  async def change(self, rules: list[dict]) -> None:
    """Pushes the whole new list, then keeps it. Raises fe.Refused and keeps nothing."""
    await self.mutate(lambda _: (rules, None))

  async def watch(self) -> None:
    """Keeps kelso-fe holding our rules, though no page is open."""
    said = ""
    while True:
      try:
        await self.stats()
        said = ""
      except (fe.Down, fe.Refused) as e:
        if str(e) != said:
          log.warning("%s", e)
          said = str(e)
      await asyncio.sleep(WATCH_SECONDS)

  def close(self) -> None:
    self.store.close()


async def serve(ctl: Controller, host: str, port: int) -> None:
  """Serves the admin app until a signal stops it; open SSE streams get 2 seconds."""
  served = uvicorn.Config(
    ctl.admin, host=host, port=port, log_level="warning", timeout_graceful_shutdown=2
  )
  watching = asyncio.create_task(ctl.watch())
  try:
    await uvicorn.Server(served).serve()
  finally:
    watching.cancel()
    await asyncio.gather(watching, return_exceptions=True)
    await ctl.fe.close()


async def main() -> None:
  logging.basicConfig(level=logging.INFO, format="%(message)s")
  ctl = Controller(Config.from_env())
  try:
    await serve(ctl, "0.0.0.0", 8001)
  finally:
    ctl.close()


if __name__ == "__main__":
  uvloop.run(main())
