"""The sign-in protocol as kelsod's hot path serves it. On its own socket so the
app most exposed to the internet, a gateway, never holds the admin socket.
"""

from collections.abc import Callable
from typing import Any

from kelso.daemon.hot_path import Handler
from kelso.lib.kelso import KelsoCtx
from kelso.lib.sign_in import HANDLERS, HostAddress, ask_host


def sip_handlers(ctx_factory: Callable[[], KelsoCtx]) -> dict[str, Handler]:
  def here_or_on_its_host(
    answer: Callable[[dict[str, Any], KelsoCtx], dict[str, Any]],
  ) -> Handler:
    def handle(request: dict[str, Any]) -> dict[str, Any]:
      if "host" not in request:
        return answer(request, ctx_factory())
      address = HostAddress(request.pop("host"), request.pop("user", None))
      return ask_host(address, request)

    return handle

  return {do: here_or_on_its_host(answer) for do, answer in HANDLERS.items()}
