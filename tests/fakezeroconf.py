from zeroconf import NonUniqueNameException


class FakeZeroconf:
  """Records what kelsod registers; names in `taken` are already on the network."""

  def __init__(self, interfaces, taken=()):
    self.interfaces = list(interfaces)
    self.taken = set(taken)
    self.services = {}
    self.closed = False

  def register_service(self, info, allow_name_change=False):
    assert not allow_name_change
    assert not self.closed
    if info.name in self.taken:
      raise NonUniqueNameException
    self.services[info.name] = info

  def unregister_service(self, info):
    del self.services[info.name]

  def close(self):
    self.closed = True


class FakeZeroconfs:
  """A `make_zeroconf` for Announcer that keeps every instance it made."""

  def __init__(self, taken=()):
    self.taken = set(taken)
    self.made: list[FakeZeroconf] = []

  def __call__(self, interfaces):
    zc = FakeZeroconf(interfaces, self.taken)
    self.made.append(zc)
    return zc

  @property
  def current(self) -> FakeZeroconf:
    return self.made[-1]

  def servers(self) -> dict[str, tuple[int, list[str]]]:
    return {
      info.server: (info.port, info.parsed_addresses())
      for info in self.current.services.values()
    }
