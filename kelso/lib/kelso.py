import json
import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path

from filelock import FileLock, Timeout

from kelso.lib.app_inventory import Inventory, build_inventory, no_bundle_message
from kelso.lib.apps import AppID
from kelso.lib.bundle import load_bundle
from kelso.lib.config import Config, load_config_file
from kelso.lib.crypto import crypto_from_config
from kelso.lib.docker import load_kelso_run_unit_status
from kelso.lib.logtab import LogTab, LogTabSnapshot
from kelso.lib.metricdb import MetricDB, Reading
from kelso.lib.observations import (
  AppObservation,
  RunState,
  app_state,
  collect_observations,
)
from kelso.lib.spec import AppSpec
from kelso.lib.store import (
  STORE_MAX_BYTES,
  AppReader,
  AppStore,
  KelsoReader,
  KelsoStore,
)

logger = logging.getLogger("kelso")

LOCK_TIMEOUT = 5.0

ACTIVITY_LOG_MAX_BYTES = 10 * 1024 * 1024
ACTIVITY_LOG_HISTORY = 2000  # records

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
  def __init__(self, config: Config):
    self.config = config
    # FileLock will not create the parent. One FileLock per path so a nested
    # acquire in this process is reentrant rather than self-deadlocking.
    self.config.lock_root.mkdir(parents=True, exist_ok=True)
    self._kelso_lock = FileLock(self.config.kelso_lockfile_path)
    self._app_locks: dict[str, FileLock] = {}
    self._logtab_cache: dict[Path, LogTabSnapshot] = {}

    self.activity_log = LogTab(
      config.activity_log,
      auto_compact_size_bytes=ACTIVITY_LOG_MAX_BYTES,
      auto_compact_history=ACTIVITY_LOG_HISTORY,
    )

    self.metrics_db = MetricDB(config.metrics_db)

  def _app_filelock(self, app: str) -> FileLock:
    lock = self._app_locks.get(app)
    if lock is None:
      lock = FileLock(self.config.app_lockfile_path(app))
      self._app_locks[app] = lock
    return lock

  @contextmanager
  def _acquire(self, lock: FileLock, path: Path, by: str, what: str) -> Generator[None]:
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

  def _cached_snapshot(self, path: Path) -> LogTabSnapshot:
    snap = self._logtab_cache.get(path)
    if snap is None:
      if not path.is_file():
        return LogTabSnapshot({})
      snap = LogTab(path, auto_compact_size_bytes=STORE_MAX_BYTES).snapshot()
      self._logtab_cache[path] = snap
    return snap

  def _invalidate_logtab(self, path: Path) -> None:
    self._logtab_cache.pop(path, None)

  def _require_kelso_lock(self) -> None:
    if not self._kelso_lock.is_locked:
      raise RuntimeError("Writing kelsodb requires holding kelso_lock")

  def _require_app_lock(self, app: str) -> None:
    lock = self._app_locks.get(app)
    if lock is None or not lock.is_locked:
      raise RuntimeError(f"Writing app store for {app} requires holding app_lock")

  @contextmanager
  def kelso_lock(self, by: str) -> Generator[KelsoStore]:
    with self._acquire(self._kelso_lock, self.config.kelso_lockfile_path, by, "kelso"):
      if self._kelso_lock.lock_counter == 1:
        self._invalidate_logtab(self.config.kelsodb_path)
      yield self.write_kelso_db()

  # Always acquire before the kelso lock.
  @contextmanager
  def app_lock(self, app: str, by: str) -> Generator[AppStore]:
    path = self.config.app_lockfile_path(app)
    lock = self._app_filelock(app)
    with self._acquire(lock, path, by, f"app {app}"):
      if lock.lock_counter == 1:
        self._invalidate_logtab(self.config.app_config_path(app))
      yield self.write_app_store(app)

  @contextmanager
  def locked(self, by: str, app: str | None = None) -> Generator[None]:
    if app is None:
      with self.kelso_lock(by):
        yield
      return
    with self.app_lock(app, by):
      with self.kelso_lock(by):
        yield

  @property
  def kelso_db(self) -> KelsoReader:
    path = self.config.kelsodb_path
    return KelsoReader.from_config(
      self.config, snapshot=lambda: self._cached_snapshot(path)
    )

  def write_kelso_db(self) -> KelsoStore:
    self._require_kelso_lock()
    path = self.config.kelsodb_path
    return KelsoStore.from_config(
      self.config,
      snapshot=lambda: self._cached_snapshot(path),
      before_write=self._require_kelso_lock,
      after_write=lambda: self._invalidate_logtab(path),
    )

  def kelso_id(self) -> str:
    return self.kelso_db.kelso_id()

  def run_path(self, app: AppID) -> Path:
    return self.config.run_root / app

  def loaded_paths(self, app: str) -> LoadedAppPaths:
    app_id = AppID(app)
    return LoadedAppPaths(app_id, self.config.app_run_path(app_id))

  @cached_property
  def inventory(self) -> Inventory:
    return build_inventory(self)

  def resolve_app_id(self, name: str, *, prefer_loaded: bool = False) -> AppID:
    return self.inventory.app_id(name, prefer_loaded=prefer_loaded)

  def is_loaded(self, app: str) -> bool:
    return self.loaded_paths(app).exists()

  def loaded_spec(self, app: str) -> "AppSpec | None":
    paths = self.loaded_paths(app)
    if not paths.manifest_path.is_file():
      return None
    try:
      return AppSpec.from_file(paths.manifest_path, paths.app_id)
    except ValueError as e:
      raise ValueError(
        f"The loaded manifest no longer parses. Run `kelso load {app}` from a "
        f"bundle that does. {e}"
      ) from e

  def readable_spec(self, app: str) -> "AppSpec | None":
    try:
      return self.loaded_spec(app)
    except ValueError:
      return None

  def require_loaded_spec(self, app: str) -> "AppSpec":
    spec = self.loaded_spec(app)
    if spec is None:
      raise ValueError(f"App {app} is not loaded; run `kelso load {app}` first")
    return spec

  def app_state(self, app: AppID) -> str:
    return app_state(
      loaded=self.is_loaded(app),
      config_exists=self.config.app_config_path(app).is_file(),
      volumes_exist=self.has_volumes(app),
    )

  def has_volumes(self, app: AppID) -> bool:
    return any((root / app).is_dir() for root in self.config.volume_roots.values())

  def bundle_spec(self, app: AppID) -> "AppSpec":
    entry = self.inventory.bundle(app)
    if entry is None:
      raise ValueError(no_bundle_message(app))
    return load_bundle(entry.path).app_spec()

  def reload_app_store(self, app: str | None = None) -> None:
    if app is None:
      root = self.config.app_config_root
      for path in [p for p in self._logtab_cache if p.parent == root]:
        self._logtab_cache.pop(path, None)
      return
    self._invalidate_logtab(self.config.app_config_path(app))

  def reload(self) -> None:
    self.config = load_config_file(self.config.config_path)
    self.__dict__.pop("inventory", None)
    self._logtab_cache.clear()

  def app_store(self, app: str) -> AppReader:
    path = self.config.app_config_path(app)
    return AppReader.from_path(
      path,
      crypto_from_config(self.config),
      snapshot=lambda: self._cached_snapshot(path),
    )

  def existing_app_store(self, app: str) -> AppReader | None:
    if not self.config.app_config_path(app).is_file():
      return None
    return self.app_store(app)

  def write_app_store(self, app: str) -> AppStore:
    self._require_app_lock(app)
    path = self.config.app_config_path(app)
    return AppStore.from_path(
      path,
      crypto_from_config(self.config),
      snapshot=lambda: self._cached_snapshot(path),
      before_write=lambda: self._require_app_lock(app),
      after_write=lambda: self._invalidate_logtab(path),
    )

  def stored_images(self, app: AppID) -> dict[str, str]:
    store = self.existing_app_store(app)
    return store.list_resolved_images() if store else {}

  def loaded_origin(self, app: str) -> Path | None:
    store = self.existing_app_store(app)
    if store is None:
      return None
    origin = store.get_meta("origin")
    return Path(origin) if origin else None

  def dev_source(self, app: str) -> Path | None:
    store = self.existing_app_store(app)
    if store is None or not store.get_meta("dev"):
      return None
    return self.loaded_origin(app)

  def manifest_stale(self, app: AppID) -> bool:
    paths = self.loaded_paths(app)
    origin = self.loaded_origin(app)
    if origin is None or not paths.manifest_path.is_file():
      return False
    source = origin / "manifest.toml"
    if not source.is_file():
      return False
    return source.read_bytes() != paths.manifest_path.read_bytes()

  def run_state(self, app: AppID) -> RunState:
    paths = self.loaded_paths(app)
    statuses = load_kelso_run_unit_status(check=True)
    return RunState(
      app_id=app,
      run_path=paths.run_path,
      compose_exists=paths.compose_path.is_file(),
      containers=statuses.get(app, ()),
    )

  def observations(self) -> tuple[AppObservation, ...]:
    collected = collect_observations(self)
    return tuple(collected[key] for key in sorted(collected))

  def record_gauge(self, name: str, reading: int | float) -> None:
    self.metrics_db.record("gauge/" + name, reading)

  def read_gauges(self, prefix: str) -> dict[str, Reading]:
    cutoff = int(datetime.now(UTC).timestamp()) - LIVE_METRIC_CUTOFF_AGE_SECONDS
    return self.metrics_db.latest("gauge/" + prefix, cutoff)
