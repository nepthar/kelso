import json
import logging
import secrets
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.fernet import InvalidToken

from kelso.lib.app_config import ConfigSource
from kelso.lib.config import Config

from . import kproxy
from .crypto import CryptoEngine, crypto_from_config
from .logtab import LogTab

logger = logging.getLogger("kelso.store")

PORT_RANGE_SIZE = 1000
KELSO_ID_KEY = "system/kelso_id"
BACKUP_RUN_KEY = "system/backup/last_run"
BACKUP_OK_KEY = "system/backup/last_ok"

STORE_MAX_BYTES = 1 * 1024 * 1024

# Set on a secret's record when a rekey appends it again under a new key: the
# value is unchanged, so the record is not a change to apply.
REKEY_FIELD = "rekey"


ROUTES_UNPUBLISHED = "routes_unpublished"
STOPPED_BY_OPERATOR = "stopped"
# Which lifecycle step failed last: "start" or "update".
FAILURE = "failed"


@dataclass(frozen=True)
class StoredConfig:
  secret: bool
  value: str
  source: ConfigSource


class JsonLogtabStore:
  def __init__(self, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    self._table = LogTab(path, auto_compact_size_bytes=STORE_MAX_BYTES)

  def write(self, key: str, value: Any) -> None:
    self._table.write(key, json.dumps(value, separators=(",", ":")))

  def read(self, key: str) -> Any:
    entry = self._table.read(key)
    return json.loads(entry.value) if entry is not None else None

  def scan(self, prefix: str = "", suffix: str = "") -> dict[str, Any]:
    matches = self._table.scan(prefix=prefix, suffix=suffix)
    return {k.removeprefix(prefix): json.loads(v.value) for k, v in matches.items()}

  def entries(self) -> dict[str, LogTab.Entry]:
    return self._table.load()

  def clear(self, prefix_or_key: str) -> None:
    if not prefix_or_key.endswith("/"):
      raise ValueError("Prefix for clear should end with /")
    self._table.clear(prefix_or_key)

  def delete(self, key: str) -> None:
    self._table.delete(key)


def _decrypt_or_none(crypto: CryptoEngine, blob: str) -> str | None:
  try:
    return crypto.decrypt(blob)
  except (InvalidToken, ValueError):
    return None


class KelsoStore:
  @classmethod
  def from_config(cls, config: Config) -> "KelsoStore":
    json_store = JsonLogtabStore(config.kelsodb_path)
    crypto = crypto_from_config(config)
    return cls(json_store, crypto, config.port_base, config.subnet_pool)

  def __init__(
    self,
    store: JsonLogtabStore,
    crypto: CryptoEngine,
    port_base: int,
    subnet_pool: str = kproxy.DEFAULT_SUBNET_POOL,
  ):
    self._store = store
    self._crypto = crypto
    self._port_base = port_base
    self._subnet_pool = subnet_pool

  # Routes stay central: a host port is contended for between apps.
  def list_routes(self, app_id: str) -> dict[str, dict[str, Any]]:
    return self._store.scan(f"routes/{app_id}/")

  def subdomain_holders(self) -> dict[str, set[str]]:
    holders: dict[str, set[str]] = {}
    for key, entry in self._store.scan("routes/").items():
      if isinstance(entry, dict) and entry.get("subdomain"):
        holders.setdefault(entry["subdomain"], set()).add(key.split("/", 1)[0])
    return holders

  def set_route(self, app_id: str, route_name: str, entry: dict[str, Any]) -> None:
    self._store.write(f"routes/{app_id}/{route_name}", entry)

  def clear_routes(self, app_id: str) -> None:
    self._store.clear(f"routes/{app_id}/")

  def list_ports(self, app_id: str) -> dict[str, dict[str, Any]]:
    return self._store.scan(f"ports/{app_id}/")

  def set_port(self, app_id: str, port_name: str, entry: dict[str, Any]) -> None:
    self._store.write(f"ports/{app_id}/{port_name}", entry)

  def typed_ports(self) -> list[tuple[str, str, dict[str, Any]]]:
    found = []
    for key, entry in self._store.scan("ports/").items():
      if isinstance(entry, dict) and entry.get("type"):
        app_id, name = key.split("/", 1)
        found.append((app_id, name, entry))
    return found

  def clear_ports(self, app_id: str) -> None:
    self._store.clear(f"ports/{app_id}/")

  def free_ports(self, reserved: Iterable[int] = ()) -> Iterator[int]:
    occupied = set(reserved)
    occupied.update(
      int(json.loads(entry.value)["host_port"])
      for key, entry in self._store.entries().items()
      if key.startswith(("routes/", "ports/"))
    )
    for port in range(self._port_base, self._port_base + PORT_RANGE_SIZE + 1):
      if port not in occupied:
        yield port
    raise ValueError(f"No free host ports remaining. Limit is {PORT_RANGE_SIZE}")

  # Central: docker refuses overlapping networks. Outlives a reload, so the
  # network is not recreated.
  def get_subnet(self, app_id: str) -> str | None:
    return self._store.read(f"subnets/{app_id}")

  def set_subnet(self, app_id: str, subnet: str) -> None:
    self._store.write(f"subnets/{app_id}", subnet)

  def clear_subnet(self, app_id: str) -> None:
    if self.get_subnet(app_id) is not None:
      self._store.delete(f"subnets/{app_id}")

  def next_free_subnet(self) -> str:
    taken = set(self._store.scan("subnets/").values())
    for net in kproxy.subnets(self._subnet_pool):
      if str(net) not in taken:
        return str(net)
    raise ValueError(
      f"No free subnets left in {self._subnet_pool} for apps behind kproxy; "
      "remove one with `kelso rm --purge`, or widen subnet_pool in config.toml"
    )

  def kelso_id(self) -> str:
    found = self._store.read(KELSO_ID_KEY)
    if isinstance(found, str) and found:
      return found
    made = secrets.token_hex(8)
    self._store.write(KELSO_ID_KEY, made)
    return made

  def record_backup_run(self, run: dict[str, Any], *, succeeded: bool) -> None:
    run = _fitted(run)
    self._store.write(BACKUP_RUN_KEY, run)
    self._store.write(f"{BACKUP_RUN_KEY}/{run['reason']}", run)
    if succeeded:
      self._store.write(BACKUP_OK_KEY, run)
      self._store.write(f"{BACKUP_OK_KEY}/{run['reason']}", run)

  def last_backup_run(
    self, reason: str | None = None, *, succeeded: bool = False
  ) -> dict[str, Any] | None:
    base = BACKUP_OK_KEY if succeeded else BACKUP_RUN_KEY
    key = base if reason is None else f"{base}/{reason}"
    found = self._store.read(key)
    return found if isinstance(found, dict) else None

  def set_token(self, key: str, value: str, expire_at_epoch_s: int = -1) -> None:
    self._store.write(
      f"system/tokens/{key}",
      {"tok": self._crypto.encrypt(value), "exp": expire_at_epoch_s},
    )

  def get_token(self, key: str) -> tuple[str, int] | tuple[None, None]:
    k = f"system/tokens/{key}"
    found = self._store.read(k)

    if not found:
      return None, None

    exp = found["exp"]
    if exp > 0 and int(time.time()) > exp:
      return None, None

    return self._crypto.decrypt(found["tok"]), exp

  def set_secret(self, name: str, value: str) -> None:
    self._store.write(f"system/secrets/{name}", self._crypto.encrypt(value))

  def get_secret(self, name: str) -> str | None:
    raw = self._store.read(f"system/secrets/{name}")
    return self._crypto.decrypt(raw) if raw is not None else None

  def rekey_secrets(self, old: CryptoEngine) -> tuple[int, list[str]]:
    written, unreadable = 0, []
    for name, blob in self._store.scan("system/secrets/").items():
      plain = _decrypt_or_none(old, blob)
      if plain is None:
        unreadable.append(f"system/secrets/{name}")
        continue
      self._store.write(f"system/secrets/{name}", self._crypto.encrypt(plain))
      written += 1
    for name, token in self._store.scan("system/tokens/").items():
      plain = _decrypt_or_none(old, token["tok"])
      if plain is None:
        unreadable.append(f"system/tokens/{name}")
        continue
      rekeyed = {**token, "tok": self._crypto.encrypt(plain)}
      self._store.write(f"system/tokens/{name}", rekeyed)
      written += 1
    return written, unreadable

  def list_secrets(self) -> list[str]:
    secrets = self._store.scan("system/secrets/")
    return sorted(secrets)

  def del_secret(self, name: str) -> None:
    self._store.delete(f"system/secrets/{name}")

  def set_repo_state(self, name: str, *, sha: str, at: str) -> None:
    self._store.write(f"repo/{name}", {"sha": sha, "at": at})

  def get_repo_state(self, name: str) -> dict[str, str] | None:
    found = self._store.read(f"repo/{name}")
    if not isinstance(found, dict):
      return None
    sha = found.get("sha")
    at = found.get("at")
    if not isinstance(sha, str) or not isinstance(at, str):
      return None
    return {"sha": sha, "at": at}

  def del_repo_state(self, name: str) -> None:
    self._store.delete(f"repo/{name}")

  def set_builtin_disabled(self, verb: str, disabled: bool) -> None:
    if disabled:
      self._store.write(f"disabled/{verb}", True)
    else:
      self._store.delete(f"disabled/{verb}")

  def disabled_builtins(self) -> set[str]:
    return set(self._store.scan("disabled/"))

  def app_ids(self) -> set[str]:
    return {
      key.split("/", 2)[1]
      for key in self._store.entries()
      if key.startswith(("routes/", "ports/", "subnets/"))
    }

  def purge_app(self, app_id: str) -> bool:
    had = (
      bool(self._store.scan(f"routes/{app_id}/"))
      or bool(self._store.scan(f"ports/{app_id}/"))
      or self.get_subnet(app_id) is not None
    )
    self.clear_routes(app_id)
    self.clear_ports(app_id)
    self.clear_subnet(app_id)
    return had


class AppStore:
  @classmethod
  def from_path(cls, path: Path, crypto: CryptoEngine) -> "AppStore":
    json_store = JsonLogtabStore(path)
    return cls(json_store, crypto)

  def __init__(self, store: JsonLogtabStore, crypto: CryptoEngine) -> None:
    self._store = store
    self._crypto = crypto

  def set_config(
    self,
    name: str,
    secret: bool,
    value: str,
    source: ConfigSource = ConfigSource.SET,
  ) -> None:
    if self._config_is(name, secret, value, source):
      return
    entry: dict[str, Any] = {
      "secret": secret,
      "value": self._crypto.encrypt(value) if secret else value,
    }
    if source is not ConfigSource.SET:
      entry["source"] = str(source)
    self._store.write(f"config/{name}", entry)

  def _config_is(
    self, name: str, secret: bool, value: str, source: ConfigSource
  ) -> bool:
    try:
      found = self.stored_config(name)
    except InvalidToken:
      return False
    return found == StoredConfig(secret, value, source)

  def unset_config(self, name: str) -> None:
    if self.has_config(name):
      self._store.delete(f"config/{name}")

  def has_config(self, name: str) -> bool:
    return self._store.read(f"config/{name}") is not None

  def stored_config(self, name: str) -> StoredConfig | None:
    return self._decode_config(self._store.read(f"config/{name}"))

  def config_reader(self) -> Callable[[str], StoredConfig | None]:
    entries = self._store.entries()

    def read(name: str) -> StoredConfig | None:
      entry = entries.get(f"config/{name}")
      return self._decode_config(json.loads(entry.value)) if entry else None

    return read

  def _decode_config(self, entry: dict | None) -> StoredConfig | None:
    if entry is None:
      return None
    secret = entry["secret"]
    raw = entry["value"]
    return StoredConfig(
      secret,
      self._crypto.decrypt(raw) if secret else raw,
      ConfigSource(entry.get("source", ConfigSource.SET)),
    )

  def rekey_secrets(self, old: CryptoEngine) -> tuple[int, list[str]]:
    written, unreadable = 0, []
    for name, entry in self._store.scan("config/").items():
      if not entry.get("secret"):
        continue
      plain = _decrypt_or_none(old, entry["value"])
      if plain is None:
        unreadable.append(f"config/{name}")
        continue
      self._store.write(
        f"config/{name}",
        {**entry, "value": self._crypto.encrypt(plain), REKEY_FIELD: True},
      )
      written += 1
    return written, unreadable

  def set_bind(self, volume_name: str, host_volume: str) -> None:
    if self._store.read(f"binds/{volume_name}") == host_volume:
      return
    self._store.write(f"binds/{volume_name}", host_volume)

  def list_binds(self) -> dict[str, str]:
    raw = self._store.scan("binds/")
    return {name: tag for name, tag in raw.items() if isinstance(tag, str)}

  def set_network_mode(self, mode: str | None) -> None:
    if self.get_network_mode() == mode:
      return
    if mode is None:
      self._store.delete("network/mode")
    else:
      self._store.write("network/mode", mode)

  def get_network_mode(self) -> str | None:
    mode = self._store.read("network/mode")
    return mode if isinstance(mode, str) else None

  def set_host(self, name: str, verdict: str | None) -> None:
    key = f"hosts/{name}"
    if self._store.read(key) == verdict:
      return
    if verdict is None:
      self._store.delete(key)
    else:
      self._store.write(key, verdict)

  def list_hosts(self) -> dict[str, str]:
    raw = self._store.scan("hosts/")
    return {name: v for name, v in raw.items() if v in ("allow", "deny")}

  def default_routes(self, names: Iterable[str], tags: list[str]) -> None:
    existing = self.list_route_assignments()
    for name in names:
      if name not in existing:
        self._store.write(f"routes/{name}", tags)

  def set_route_assignment(self, route_name: str, tags: list[str]) -> None:
    if self.get_route_assignment(route_name) == tags:
      return
    self._store.write(f"routes/{route_name}", tags)

  def get_route_assignment(self, route_name: str) -> list[str] | None:
    return self._store.read(f"routes/{route_name}")

  def list_route_assignments(self) -> dict[str, list[str]]:
    return self._store.scan("routes/")

  def set_backup_bulk(self, volume_name: str, on: bool) -> None:
    self._store.write(f"backup/{volume_name}", on)

  def backed_up_bulk(self) -> set[str]:
    return {name for name, on in self._store.scan("backup/").items() if on is True}

  def set_cron_disabled(self, job: str, disabled: bool) -> None:
    if disabled:
      self._store.write(f"cron/{job}/disabled", True)
    else:
      self._store.delete(f"cron/{job}/disabled")

  def disabled_cron(self) -> set[str]:
    return {key.split("/")[0] for key in self._store.scan("cron/", "/disabled")}

  def clear_flags(self, *flags: str) -> None:
    meta = self.metadata(*flags)
    for flag in flags:
      if meta.get(flag):
        self.set_meta(flag, None)

  def set_meta(self, name: str, value: Any) -> None:
    self._store.write(f"meta/{name}", value)

  def metadata(self, *names: str) -> dict[str, Any]:
    entries = self._store.entries()
    return {
      name: json.loads(entry.value)
      for name in names
      if (entry := entries.get(f"meta/{name}"))
    }

  def get_meta(self, name: str) -> Any:
    return self._store.read(f"meta/{name}")

  def list_resolved_images(self) -> dict[str, str]:
    raw = self._store.scan("meta/images/")
    return {unit: ref for unit, ref in raw.items() if isinstance(ref, str)}

  def set_resolved_images(self, resolved: Mapping[str, str]) -> None:
    current = self.list_resolved_images()
    for unit in sorted(current.keys() - resolved.keys()):
      self._store.delete(f"meta/images/{unit}")
    for unit, ref in sorted(resolved.items()):
      if current.get(unit) != ref:
        self._store.write(f"meta/images/{unit}", ref)


def _fitted(run: dict[str, Any]) -> dict[str, Any]:
  failed: list[str] = run["failed"]
  shown, length = len(failed), 500
  while True:
    hidden = len(failed) - shown
    fitted = {
      **run,
      "failed": [f[:length] for f in failed[:shown]]
      + ([f"and {hidden} more"] if hidden else []),
    }
    if len(json.dumps(fitted, separators=(",", ":"))) <= LogTab.MAX_VAL_LENGTH:
      return fitted
    if shown > 1:
      shown -= 1
    elif length > 100:
      length //= 2
    else:
      return fitted
