import ipaddress
import re
import socket
from dataclasses import dataclass

import psutil

# Linux caps an interface name at 15 bytes (IFNAMSIZ less its NUL).
_ADAPTER_NAME = re.compile(r"[A-Za-z0-9_.@-]{1,15}")


class RouteAddressError(ValueError):
  pass


@dataclass(frozen=True)
class RouteAddress:
  ip: str = ""
  adapters: tuple[str, ...] = ()

  def __str__(self) -> str:
    return self.ip or ",".join(self.adapters)

  def __bool__(self) -> bool:
    return bool(self.ip or self.adapters)

  def addresses(self) -> tuple[str, ...]:
    if self.ip:
      return (self.ip,)
    if not self.adapters:
      return ()
    found = adapter_addresses()
    addresses = tuple(ip for name in self.adapters for ip in found.get(name, ()))
    if addresses:
      return addresses
    unknown = ", ".join(name for name in self.adapters if name not in found)
    empty = ", ".join(name for name in self.adapters if name in found)
    wrong = [f"no such adapter {unknown}"] if unknown else []
    wrong += [f"{empty} has no IPv4 address"] if empty else []
    raise RouteAddressError(f"route_address: {', and '.join(wrong)}")

  def first(self) -> str:
    addresses = self.addresses()
    return addresses[0] if addresses else ""


def parse_route_address(raw: str) -> RouteAddress:
  raw = raw.strip()
  if not raw:
    return RouteAddress()
  if _is_ip(raw):
    return RouteAddress(ip=str(ipaddress.ip_address(raw)))

  names = [name.strip() for name in raw.split(",")]
  if any(_is_ip(name) for name in names):
    raise RouteAddressError(
      f"route_address: {raw!r} mixes addresses; give a single IP address, or "
      f"only adapter names"
    )
  if "" in names:
    raise RouteAddressError(f"route_address: empty adapter name in {raw!r}")
  for name in names:
    if not _ADAPTER_NAME.fullmatch(name) or name in (".", ".."):
      raise RouteAddressError(
        f"route_address: {name!r} is neither an IP address nor an adapter name "
        f"such as eth0"
      )
  if repeated := sorted({name for name in names if names.count(name) > 1}):
    raise RouteAddressError(
      f"route_address: {', '.join(repeated)} listed more than once"
    )
  return RouteAddress(adapters=tuple(names))


def adapter_addresses() -> dict[str, list[str]]:
  return {
    name: [a.address for a in addrs if a.family == socket.AF_INET]
    for name, addrs in psutil.net_if_addrs().items()
  }


def _is_ip(text: str) -> bool:
  try:
    ipaddress.ip_address(text)
  except ValueError:
    return False
  return True
