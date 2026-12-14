"""Who may call kelsod: its realms, and for a caller that cannot open a socket,
the tokens in conf/access.logtab and the certificate each one pins.
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from kelso.lib.config import Config
from kelso.lib.logtab import LogTab
from kelso.lib.tls import certificate, fingerprint

logger = logging.getLogger("kelso.access")

CALLER = re.compile(r"(app|kelso|cli):[A-Za-z0-9][A-Za-z0-9._-]{0,252}")
CALLER_FORMS = "app:<app id>, kelso:<host> or cli:<host>"


class Realm(StrEnum):
  ADMIN = "admin"
  APP = "app"
  SIGN_IN = "sign_in"

  def grants(self, realm: "Realm") -> bool:
    return self in (realm, Realm.ADMIN)


@dataclass(frozen=True)
class Grant:
  id: str
  realm: Realm
  caller: str
  issued: str


def kelsod_certificate(config: Config) -> tuple[Path, Path]:
  folder = config.kelsod_tls_root
  cert, key = folder / "cert.pem", folder / "key.pem"
  if cert.is_file() and key.is_file():
    return cert, key
  folder.mkdir(parents=True, exist_ok=True)
  folder.chmod(0o700)
  # Callers pin it, so nothing reads its name or its dates.
  made = certificate(folder, "kelsod", days=36500, subject="kelsod")
  key.chmod(0o600)
  return made


def _tokens(config: Config) -> LogTab:
  return LogTab(config.access_tokens_path, title="Who may call kelsod over HTTPS")


def _digest(secret: str) -> str:
  return hashlib.sha256(secret.encode()).hexdigest()


def issue(config: Config, realm: str, caller: str) -> str:
  if realm not in Realm:
    raise ValueError(f"{realm!r} is not a realm; they are " + ", ".join(Realm))
  if not CALLER.fullmatch(caller):
    raise ValueError(f"A caller is {CALLER_FORMS}; got {caller!r}")
  cert, _ = kelsod_certificate(config)
  tokens = _tokens(config)
  taken = tokens.load()
  id = secrets.token_hex(4)
  while id in taken:
    id = secrets.token_hex(4)
  secret = secrets.token_urlsafe(32)
  entry = {"realm": realm, "caller": caller, "sha256": _digest(secret)}
  tokens.write(id, json.dumps(entry))
  return f"{id}.{secret}.{fingerprint(cert)}"


def _held(id: str, entry: LogTab.Entry) -> tuple[Grant, str] | None:
  try:
    held = json.loads(entry.value)
    grant = Grant(id, Realm(held["realm"]), held["caller"], entry.ts)
    digest = held["sha256"]
  except (ValueError, TypeError, KeyError):
    return None
  return (grant, digest) if isinstance(digest, str) else None


def grants(config: Config) -> list[Grant]:
  found = []
  for id, entry in _tokens(config).load().items():
    held = _held(id, entry)
    if held is None:
      logger.warning(
        "access token %s in %s is malformed and reaches nothing; "
        "`kelso access revoke %s` removes it",
        id,
        config.access_tokens_path,
        id,
      )
      continue
    found.append(held[0])
  return found


def revoke(config: Config, id: str) -> None:
  tokens = _tokens(config)
  if id not in tokens.load():
    raise ValueError(f"No access token {id!r}; `kelso access list` shows them")
  tokens.delete(id)


def check(config: Config, token: str) -> Grant | None:
  id, _, rest = token.partition(".")
  secret = rest.partition(".")[0]
  if not config.access_tokens_path.is_file():
    return None
  entry = _tokens(config).load().get(id)
  if entry is None:
    return None
  held = _held(id, entry)
  if held is None or not hmac.compare_digest(_digest(secret), held[1]):
    return None
  return held[0]
