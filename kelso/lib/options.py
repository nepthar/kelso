from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, get_args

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


RunGroup = Literal["always", "service", "network", "early_app", "app", "late_app"]
# In the order they start; they stop in reverse.
RUN_GROUPS: tuple[str, ...] = get_args(RunGroup)
DEFAULT_RUN_GROUP = "app"
# Up with kelsod and docker, and left alone by `kelso up` and `kelso down`.
ALWAYS = "always"
# The rest are apps: what `kelso ps` lists and `kelso list apps` prints.
SERVICE_RUN_GROUPS = ("always", "service", "network")


RUN_GROUP_LABELS = (
  "always: up with kelsod; up and down leave it alone",
  "service: what apps or networking depend on",
  "network: gateways, proxies, tunnels",
  "early_app: before the other apps",
  "app (default)",
  "late_app: after everything else",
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
