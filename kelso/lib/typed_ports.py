"""Which loaded apps have a port of each type, read from kelso_db."""

from dataclasses import dataclass

from kelso.lib.kelso import KelsoCtx


@dataclass(frozen=True)
class TypedPort:
  app: str
  name: str
  host_port: int


def ports_of(port_type: str, ctx: KelsoCtx) -> tuple[TypedPort, ...]:
  """Every loaded app's port of that type, by app then name."""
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
