from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from kelso.lib.kproxy import endpoint_name

if TYPE_CHECKING:
  from kelso.lib.config import Config

CONN_KEY_PREFIX = "conn."


@dataclass(frozen=True)
class MountKind:
  name: str
  desc: str
  host_path: Callable[["Config"], Path]
  properties: Callable[["Config", str], dict[str, str]]
  property_names: tuple[str, ...]


MOUNT_KINDS = {
  kind.name: kind
  for kind in (
    MountKind(
      "kelso.admin",
      "kelsod's admin API: full control of kelso",
      lambda config: config.admin_socket_path.parent,
      lambda config, mounted: {"socket": f"{mounted}/admin.sock"},
      ("socket",),
    ),
    MountKind(
      "kelso.sign_in",
      "kelsod's sign-in API: starts sign-ins for apps with [sign_in.<route>]",
      lambda config: config.sign_in_socket_path.parent,
      lambda config, mounted: {"socket": f"{mounted}/sign_in.sock"},
      ("socket",),
    ),
    MountKind(
      "kelso.app",
      "kelsod's app API: reads every recorded metric and every app's icon",
      lambda config: config.app_socket_path.parent,
      lambda config, mounted: {"socket": f"{mounted}/app.sock"},
      ("socket",),
    ),
    MountKind(
      "docker.admin",
      "the docker daemon: full control of the host",
      lambda config: Path("/var/run/docker.sock"),
      lambda config, mounted: {"socket": mounted, "host": f"unix://{mounted}"},
      ("socket", "host"),
    ),
  )
}


@dataclass(frozen=True)
class MountConnection:
  kind: MountKind

  @property
  def property_names(self) -> tuple[str, ...]:
    return self.kind.property_names


@dataclass(frozen=True)
class WebConnection:
  hosts: tuple[str, ...]
  property_names: ClassVar[tuple[str, ...]] = ()


@dataclass(frozen=True)
class HttpConnection:
  # May hold `${config}` references.
  address: str
  property_names: ClassVar[tuple[str, ...]] = ("host", "url")

  @staticmethod
  def properties(host: str) -> dict[str, str]:
    return {"host": host, "url": f"http://{host}"}


NetworkConnection = WebConnection | HttpConnection
Connection = MountConnection | NetworkConnection


def network_connections(
  connections: Mapping[str, Connection],
) -> dict[str, NetworkConnection]:
  network = {}
  for name, conn in connections.items():
    match conn:
      case WebConnection() | HttpConnection():
        network[name] = conn
  return network


@dataclass(frozen=True)
class WebRules:
  listed: dict[str, tuple[str, ...]]
  allowed_by_you: tuple[str, ...]
  denied_by_you: tuple[str, ...]

  @property
  def allowed_hosts(self) -> list[str]:
    hosts = [host for group in self.listed.values() for host in group]
    return hosts + list(self.allowed_by_you)


def web_rules(
  connections: Mapping[str, Connection], decisions: Mapping[str, str]
) -> WebRules:
  listed = {}
  for name, entry in connections.items():
    match entry:
      case WebConnection():
        # Only an identical rule is replaced. kproxy matches more specific names.
        hosts = tuple(
          host for host in entry.hosts if decisions.get(endpoint_name(host)) != "deny"
        )
        if hosts:
          listed[name] = hosts
  return WebRules(
    listed,
    tuple(sorted(host for host, choice in decisions.items() if choice == "allow")),
    tuple(sorted(host for host, choice in decisions.items() if choice == "deny")),
  )


def guest_path(name: str) -> str:
  return f"/run/kelso/conn/{name}"
