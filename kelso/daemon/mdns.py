"""kelsod's mDNS responder: announces `kelso.lib.mdns.wanted` names on route_address."""

import logging
import threading
from collections.abc import Callable, Collection

from zeroconf import NonUniqueNameException, ServiceInfo, Zeroconf

from kelso.lib.kelso import KelsoCtx
from kelso.lib.mdns import (
  MDNS_CONFLICTS,
  MDNS_NAMES,
  MDNS_SUFFIX,
  Announcement,
  announced,
  conflicts,
  wanted,
)
from kelso.lib.route_address import RouteAddressError

logger = logging.getLogger("kelso.mdns")


def _zeroconf(interfaces: list[str]) -> Zeroconf:
  return Zeroconf(interfaces=interfaces)


def _service_info(
  announcement: Announcement, addresses: tuple[str, ...]
) -> ServiceInfo:
  kind = f"_{announcement.scheme}._tcp.local."
  label = announcement.name.removesuffix(MDNS_SUFFIX)
  return ServiceInfo(
    kind,
    f"{label}.{kind}",
    port=announcement.port,
    server=f"{announcement.name}.",
    parsed_addresses=list(addresses),
  )


class Announcer:
  def __init__(self, make_zeroconf: Callable[[list[str]], Zeroconf] = _zeroconf):
    self._make_zeroconf = make_zeroconf
    self._lock = threading.Lock()
    self._zeroconf: Zeroconf | None = None
    self._addresses: tuple[str, ...] = ()
    self._registered: dict[str, tuple[Announcement, ServiceInfo]] = {}
    # Names someone else on the network holds; tried again only once they change.
    self._taken: dict[str, Announcement] = {}
    # What is in each app's meta now; None until the first sync reads it.
    self._recorded: dict[str, tuple[dict[str, str], list[str]]] | None = None

  def sync(self, ctx: KelsoCtx, running: Collection[str]) -> None:
    with self._lock:
      try:
        addresses = ctx.config.route_address.addresses()
      except RouteAddressError:
        addresses = ()
      if addresses != self._addresses:
        self._withdraw_all()
        if addresses:
          self._zeroconf = self._make_zeroconf(list(addresses))
        self._addresses = addresses
      want = {a.name: a for a in wanted(ctx, running)} if addresses else {}

      for name, (announcement, info) in list(self._registered.items()):
        if want.get(name) != announcement:
          self._zeroconf.unregister_service(info)
          del self._registered[name]
      self._taken = {n: a for n, a in self._taken.items() if want.get(n) == a}
      for name, announcement in want.items():
        if name not in self._registered and name not in self._taken:
          self._register(announcement)
      self._record(ctx)

  def close(self, ctx: KelsoCtx) -> None:
    with self._lock:
      self._withdraw_all()
      self._record(ctx)

  def _register(self, announcement: Announcement) -> None:
    info = _service_info(announcement, self._addresses)
    try:
      self._zeroconf.register_service(info, allow_name_change=False)
    except NonUniqueNameException:
      logger.warning(
        "%s: %s is already in use on the local network; not announcing it",
        announcement.app,
        announcement.name,
      )
      self._taken[announcement.name] = announcement
      return
    logger.info(
      "%s: announcing %s on %s",
      announcement.app,
      announcement.name,
      ", ".join(self._addresses),
    )
    self._registered[announcement.name] = (announcement, info)

  def _withdraw_all(self) -> None:
    if self._zeroconf is not None:
      for _, info in self._registered.values():
        self._zeroconf.unregister_service(info)
      self._zeroconf.close()
    self._zeroconf = None
    self._addresses = ()
    self._registered = {}
    self._taken = {}

  def _record(self, ctx: KelsoCtx) -> None:
    state: dict[str, tuple[dict[str, str], list[str]]] = {}
    for announcement, _ in self._registered.values():
      state.setdefault(announcement.app, ({}, []))[0][announcement.route] = (
        announcement.name
      )
    for announcement in self._taken.values():
      state.setdefault(announcement.app, ({}, []))[1].append(announcement.name)

    if self._recorded is None:
      # A kelsod that stopped without closing left its records behind.
      self._recorded = {}
      for app in ctx.inventory.loaded:
        if ctx.config.app_config_path(app).is_file():
          store = ctx.app_store(app)
          left = (announced(store), sorted(conflicts(store)))
          if left != ({}, []):
            self._recorded[app] = left

    for app in sorted(set(state) | set(self._recorded)):
      names, taken = state.get(app, ({}, []))
      taken.sort()
      if self._recorded.get(app, ({}, [])) == (names, taken):
        continue
      # Never write into a config an app no longer has: that would recreate it.
      if ctx.config.app_config_path(app).is_file():
        store = ctx.app_store(app)
        store.set_meta(MDNS_NAMES, names or None)
        store.set_meta(MDNS_CONFLICTS, taken or None)
    self._recorded = {app: entry for app, entry in state.items()}
