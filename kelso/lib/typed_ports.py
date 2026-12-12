"""Typed ports: those only kelsod speaks to, published where only it reaches them."""

import urllib.request
from dataclasses import dataclass

from kelso.lib.kelso import KelsoCtx

# Where run_layout publishes every typed port.
PRIVATE_ADDRESS = "127.0.0.1"


@dataclass(frozen=True)
class TypedPort:
  app: str
  name: str
  host_port: int

  def url(self, path: str) -> str:
    return f"http://{PRIVATE_ADDRESS}:{self.host_port}{path}"


def ports_of(port_type: str, ctx: KelsoCtx) -> tuple[TypedPort, ...]:
  return tuple(
    sorted(
      (
        TypedPort(app, name, entry["host_port"])
        for app, name, entry in ctx.kelso_db.typed_ports()
        if entry["type"] == port_type
      ),
      key=lambda port: (port.app, port.name),
    )
  )


def app_port(app: str, port_type: str, ctx: KelsoCtx) -> TypedPort | None:
  return next(
    (
      TypedPort(app, name, entry["host_port"])
      for name, entry in sorted(ctx.kelso_db.list_ports(app).items())
      if entry.get("type") == port_type
    ),
    None,
  )


class _NoRedirects(urllib.request.HTTPRedirectHandler):
  def redirect_request(self, *args, **kwargs):
    return None


# A redirect could send kelsod, and its secret, to another app's port; a proxy
# from the environment would take them off the host.
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects)
