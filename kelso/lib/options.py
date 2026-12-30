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


DEFAULT_RUN_GROUP = "app"
SERVICE_RUN_GROUPS = ("service", "network")
RUN_GROUPS = (*SERVICE_RUN_GROUPS, DEFAULT_RUN_GROUP)
RunGroup = Literal["service", "network", "app"]
SERVICES, APPS = "services", "apps"
RUN_GROUP_LABELS = (
  "service: what apps or networking depend on",
  "network: gateways, proxies, tunnels",
  "app (default)",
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
      lambda app: app.stem,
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
