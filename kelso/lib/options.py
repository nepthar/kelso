from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from kelso.lib.apps import AppID
from kelso.lib.util import validate_identifier


@dataclass(frozen=True)
class AppOption:
  name: str
  desc: str
  default: Callable[[AppID], str]
  check: Callable[[str], None]
  choices: tuple[str, ...] | None = None
  labels: tuple[str, ...] = ()

  def validate(self, value: str) -> None:
    try:
      self.check(value)
    except ValueError as error:
      raise ValueError(f"{self.name} {value!r}: {error}") from None


def _subdomain(value: str) -> None:
  try:
    validate_identifier(value)
  except ValueError:
    raise ValueError("use letters, digits, _ and -, with no periods") from None


# Every run group, in the order they start (they stop in reverse): its name,
# whether its apps are services, and what `kelso config` says of it.
_RUN_GROUP_TABLE: tuple[tuple[str, bool, str], ...] = (
  ("always", True, "up with kelsod; up and down leave it alone"),
  ("service", True, "what apps or networking depend on"),
  ("network", True, "gateways, proxies, tunnels"),
  ("early_app", False, "before the other apps"),
  ("app", False, ""),
  ("late_app", False, "after everything else"),
)
DEFAULT_RUN_GROUP = "app"
# Up with kelsod and docker, and left alone by `kelso up` and `kelso down`.
ALWAYS = "always"

RUN_GROUPS = tuple(name for name, _, _ in _RUN_GROUP_TABLE)
RunGroup = Literal[*RUN_GROUPS]
SERVICE_RUN_GROUPS = tuple(name for name, service, _ in _RUN_GROUP_TABLE if service)
APP_RUN_GROUPS = tuple(name for name, service, _ in _RUN_GROUP_TABLE if not service)
# The two words `kelso up`, `kelso down` and `[kelsod] up_at_boot` take.
SERVICES, APPS = "services", "apps"
RUN_GROUP_LABELS = tuple(
  name
  + (" (default)" if name == DEFAULT_RUN_GROUP else "")
  + (f": {desc}" if desc else "")
  for name, _, desc in _RUN_GROUP_TABLE
)


def _run_group(value: str) -> None:
  if value not in RUN_GROUPS:
    raise ValueError(f"must be one of {', '.join(RUN_GROUPS)}")


APP_OPTIONS: dict[str, AppOption] = {
  option.name: option
  for option in (
    AppOption(
      "subdomain",
      "Subdomain for published routes",
      lambda app: AppID(app).stem,
      _subdomain,
    ),
    AppOption(
      "run_group",
      "When this app starts among the others, with `kelso up` and at boot",
      lambda app: DEFAULT_RUN_GROUP,
      _run_group,
      RUN_GROUPS,
      RUN_GROUP_LABELS,
    ),
  )
}


def validate_option(name: str, value: str) -> None:
  option = APP_OPTIONS.get(name)
  if option is not None:
    option.validate(value)
