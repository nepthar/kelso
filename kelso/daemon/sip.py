"""The sign-in protocol as kelsod's listener serves it, in the sign_in realm."""

import asyncio
from collections.abc import Callable
from typing import Any

from kelso.daemon.listener import Call, KelsodRequest
from kelso.lib.kelso import KelsoCtx
from kelso.lib.kelsod_access import Realm
from kelso.lib.sign_in import HANDLERS, HostAddress, ask_host

_READS = frozenset({"apps"})


def sip_calls(ctx_factory: Callable[[], KelsoCtx]) -> dict[str, Call]:
  def here_or_on_its_host(
    verb: str, answer: Callable[[dict[str, Any], KelsoCtx], dict[str, Any]]
  ) -> Call:
    def blocking(request: dict[str, Any]) -> dict[str, Any]:
      if "host" not in request:
        return answer(request, ctx_factory())
      address = HostAddress(request.pop("host"), request.pop("user", None))
      return ask_host(address, request)

    async def handle(request: KelsodRequest) -> dict[str, Any]:
      return await asyncio.to_thread(blocking, {**request.args, "do": verb})

    return Call(handle, reads=verb in _READS)

  return {
    f"{Realm.SIGN_IN}.{verb}": here_or_on_its_host(verb, answer)
    for verb, answer in HANDLERS.items()
  }
