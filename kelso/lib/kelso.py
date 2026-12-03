import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from kelso.lib.app_inventory import Inventory, build_inventory, no_bundle_message
from kelso.lib.apps import AppID
from kelso.lib.bundle import KelsoApp, load_bundle
from kelso.lib.config import Config
from kelso.lib.crypto import CryptoEngine, crypto_from_config
from kelso.lib.docker import KelsoRunUnitStatus, load_unit_status
from kelso.lib.logtab import LogTab
from kelso.lib.observations import (
  AppObservation,
  RunState,
  app_state,
  collect_observations,
)
from kelso.lib.options import APP_OPTIONS
from kelso.lib.run_layout import (
  AppRunData,
  ConfigIssue,
  host_volume_paths,
  make_compose_dict,
)
from kelso.lib.spec import KELSO_APP_ID_LABEL, AppSpec
from kelso.lib.store import AppStore, KelsoStore

logger = logging.getLogger("kelso")

LOCK_TIMEOUT = 5.0

ACTIVITY_LOG_MAX_BYTES = 10 * 1024 * 1024
ACTIVITY_LOG_HISTORY = 2000  # records
# A backstop only: the metrics-rollup job keeps the log far below this.
METRICS_LOG_MAX_BYTES = 25 * 1024 * 1024
METRICS_LOG_HISTORY = 250_000  # records

# Lives in the app's config store, so `--purge` clears it and nothing else does.

LIVE_METRIC_CUTOFF_AGE_SECONDS = 60 * 60 * 2


def lock_timeout() -> float:
  return float(os.environ.get("KELSO_LOCK_TIMEOUT", LOCK_TIMEOUT))


def _lock_now() -> str:
  return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def write_lock_holder(path: Path, by: str) -> None:
  # filelock truncates on acquire, so call this after acquiring.
  path.write_text(
    json.dumps(
      {"by": by, "pid": os.getpid(), "at": _lock_now()},
      separators=(",", ":"),
    )
  )


def lock_holder_hint(path: Path) -> str:
  try:
    record = json.loads(path.read_text())
  except (OSError, json.JSONDecodeError, ValueError):
    return ""
  return (
    f"Held by `kelso {record.get('by', '?')}` "
    f"(pid {record.get('pid', '?')}, since {record.get('at', '?')}).\n"
  )


@dataclass(frozen=True)
class LoadedAppPaths:
  app_id: AppID
  run_path: Path

  def exists(self) -> bool:
    return self.manifest_path.is_file()

  @property
  def compose_path(self) -> Path:
    return self.run_path / "compose.yml"

  @property
  def bundle_path_in_run(self) -> Path:
    return self.run_path / "app_bundle"

  @property
  def manifest_path(self) -> Path:
    return self.bundle_path_in_run / "manifest.toml"


class KelsoCtx:
  # What `kelso dev` runs differently, it overrides here: see DevKelsoCtx.
  app_label = KELSO_APP_ID_LABEL
  config_cmd = "kelso config"
  # Addresses a port is published on; none is every interface.
  port_binds: tuple[str, ...] = ()

  def __init__(self, config: Config):
    self.config = config
    # FileLock will not create the parent. One FileLock per path so a nested
    # acquire in this process is reentrant rather than self-deadlocking.
    self.config.lock_root.mkdir(parents=True, exist_ok=True)
    self._kelso_lock = FileLock(self.config.kelso_lockfile_path)
    self._app_locks: dict[str, FileLock] = {}

    self.activity_log = LogTab(
      config.activity_log,
      auto_compact_size_bytes=ACTIVITY_LOG_MAX_BYTES,
      auto_compact_history=ACTIVITY_LOG_HISTORY,
    )

    # Only kelsod's job thread writes this, so compacting in place is safe.
    self.metrics_log = LogTab(
      config.metrics_log,
      auto_compact_size_bytes=METRICS_LOG_MAX_BYTES,
      auto_compact_history=METRICS_LOG_HISTORY,
    )
    self._current_metrics: list[tuple[str, LogTab.Entry]] | None = None

  def _app_filelock(self, app: AppID | str) -> FileLock:
    key = str(app)
    lock = self._app_locks.get(key)
    if lock is None:
      lock = FileLock(self.config.app_lockfile_path(key))
      self._app_locks[key] = lock
    return lock

  @contextmanager
  def _acquire(self, lock: FileLock, path: Path, by: str, what: str) -> Iterator[None]:
    timeout = lock_timeout()
    try:
      with lock.acquire(timeout=timeout):
        if lock.lock_counter == 1:
          write_lock_holder(path, by)
        yield
    except Timeout:
      raise ValueError(
        f"Another process has locked {what}. Giving up after "
        f"{timeout:g} seconds.\n"
        f"{lock_holder_hint(path)}"
        f"If no other kelso is running, remove {path}"
      ) from None

  @contextmanager
  def kelso_lock(self, by: str) -> Iterator[None]:
    with self._acquire(self._kelso_lock, self.config.kelso_lockfile_path, by, "kelso"):
      yield

  # Always acquire before the kelso lock.
  @contextmanager
  def app_lock(self, app: AppID | str, by: str) -> Iterator[None]:
    path = self.config.app_lockfile_path(app)
    with self._acquire(self._app_filelock(app), path, by, f"app {app}"):
      yield

  @contextmanager
  def locked(self, by: str, app: AppID | str | None = None) -> Iterator[None]:
    if app is None:
      with self.kelso_lock(by):
        yield
      return
    with self.app_lock(app, by):
      with self.kelso_lock(by):
        yield

  @cached_property
  def kelso_db(self) -> KelsoStore:
    return KelsoStore.from_config(self.config)

  @cached_property
  def crypto(self) -> CryptoEngine:
    return crypto_from_config(self.config)

  def unit_status(self) -> dict[str, tuple[KelsoRunUnitStatus, ...]]:
    return load_unit_status(self.app_label)

  def compose_dict(self, spec: AppSpec, run_data: AppRunData) -> dict[str, Any]:
    return make_compose_dict(spec, run_data)

  def host_volume_paths(
    self, spec: AppSpec, issues: list[ConfigIssue]
  ) -> dict[str, Path]:
    """Where each bound host volume is; one that can't be used is an issue."""
    binds = self.app_store(spec.app).list_binds()
    return host_volume_paths(spec, binds, self.config, issues, self.config_cmd)

  def freeze(self, bundle: KelsoApp, target: Path) -> None:
    bundle.extract_to(target)

  def live_source(self, app: AppID | str) -> Path | None:
    """The folder app volumes mount from instead of the frozen bundle, if any."""
    return None

  def run_path(self, app: AppID | str) -> Path:
    app_id = str(app)
    return self.config.run_root / app_id

  def loaded_paths(self, app: AppID | str) -> LoadedAppPaths:
    app_id = AppID(app)
    return LoadedAppPaths(app_id, self.config.app_run_path(app_id))

  @cached_property
  def inventory(self) -> Inventory:
    return build_inventory(self)

  def resolve_app_id(self, name: str, *, prefer_loaded: bool = False) -> AppID:
    return self.inventory.app_id(name, prefer_loaded=prefer_loaded)

  def is_loaded(self, app: AppID | str) -> bool:
    return self.loaded_paths(app).exists()

  def app_option(self, app: AppID | str, name: str) -> str:
    _, value = self.app_store(app).get_config(name)
    if value is None:
      try:
        spec = self.loaded_spec(app)
      except ValueError:
        # `up` orders every app by this; `start` is what refuses a broken one.
        spec = None
      value = spec.config[name].default if spec else None
    return value or APP_OPTIONS[name].default(AppID(app))

  def loaded_spec(self, app: AppID | str) -> "AppSpec | None":
    paths = self.loaded_paths(app)
    if not paths.manifest_path.is_file():
      return None
    try:
      return AppSpec.from_file(paths.manifest_path, paths.app_id)
    except ValueError as e:
      raise ValueError(
        f"{app}'s loaded manifest no longer parses; `kelso load {app}` from a "
        f"bundle that does. {e}"
      ) from e

  def require_loaded_spec(self, app: AppID | str) -> "AppSpec":
    spec = self.loaded_spec(app)
    if spec is None:
      raise ValueError(f"App {app} is not loaded; run `kelso load {app}` first")
    return spec

  def app_state(self, app: AppID | str) -> str:
    return app_state(
      loaded=self.is_loaded(app),
      config_exists=self.config.app_config_path(app).is_file(),
      volumes_exist=self.has_volumes(app),
    )

  def has_volumes(self, app: AppID | str) -> bool:
    return any((root / app).is_dir() for root in self.config.volume_roots.values())

  def bundle_spec(self, app: AppID) -> "AppSpec":
    entry = self.inventory.bundle(app)
    if entry is None:
      raise ValueError(no_bundle_message(app))
    return load_bundle(entry.path).app_spec()

  def app_store(self, app: AppID | str) -> AppStore:
    return AppStore.from_path(self.config.app_config_path(app), self.crypto)

  def existing_app_store(self, app: AppID | str) -> AppStore | None:
    """The app's store if it has one; `app_store` creates it on contact."""
    if not self.config.app_config_path(app).is_file():
      return None
    return self.app_store(app)

  def loaded_origin(self, app: AppID | str) -> Path | None:
    store = self.existing_app_store(app)
    if store is None:
      return None
    origin = store.get_meta("origin")
    return Path(origin) if origin else None

  def manifest_stale(self, app: AppID | str) -> bool:
    paths = self.loaded_paths(app)
    origin = self.loaded_origin(app)
    if origin is None or not paths.manifest_path.is_file():
      return False
    source = origin / "manifest.toml"
    if not source.is_file():
      return False
    return source.read_bytes() != paths.manifest_path.read_bytes()

  def run_state(self, app_id: AppID | str) -> RunState:
    resolved = AppID(app_id)
    paths = self.loaded_paths(resolved)
    return RunState(
      app_id=resolved,
      run_path=paths.run_path,
      run_dir_exists=paths.run_path.is_dir(),
      compose_exists=paths.compose_path.is_file(),
      containers=self.unit_status().get(resolved, ()),
    )

  def observations(self) -> tuple[AppObservation, ...]:
    collected = collect_observations(self)
    return tuple(collected[key] for key in sorted(collected))

  def record_gauge(self, name: str, reading: int | float) -> None:
    key = "gauge/" + name
    self.metrics_log.write(key, str(reading))

  def metrics(self) -> list[tuple[str, LogTab.Entry]]:
    """Every gauge reading, read from the metrics log once per context."""
    if self._current_metrics is None:
      self._current_metrics = self.metrics_log.history("gauge/")
    return self._current_metrics

  def read_gauges(self, prefix: str) -> dict[str, LogTab.Entry]:
    prefix = "gauge/" + prefix
    abs_cutoff = int(datetime.now(UTC).timestamp()) - LIVE_METRIC_CUTOFF_AGE_SECONDS
    latest = {k: e for k, e in self.metrics() if k.startswith(prefix)}
    return {
      key: entry for key, entry in latest.items() if entry.unix_seconds >= abs_cutoff
    }
