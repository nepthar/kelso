"""The recovery phrase, the keys derived from it, and secrets made or encrypted with them."""

import base64
import hashlib
import re
import secrets
import string
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from mnemonic import Mnemonic

from kelso.lib.logtab import LogTab

WORDS = 12

SEED_KEY = "seed"

# The label for the key that encrypts secrets. A new use gets its own label,
# never this one, so a key for one thing cannot decrypt another.
SECRETS_LABEL = "kelso/secrets/v1"
# The backup repository's password, so the phrase alone opens a backup.
BACKUP_LABEL = "kelso/backup/v1"

_WORDLIST = Mnemonic("english")


def new_entropy() -> bytes:
  return secrets.token_bytes(16)


def phrase(entropy: bytes) -> list[str]:
  return _WORDLIST.to_mnemonic(entropy).split()


def entropy_from_phrase(words: Iterable[str]) -> bytes:
  cleaned = [w.strip().lower() for w in words if w.strip()]
  if len(cleaned) != WORDS:
    raise ValueError(f"A recovery phrase is {WORDS} words; got {len(cleaned)}")
  if unknown := [w for w in cleaned if w not in _WORDLIST.wordlist]:
    raise ValueError(f"Not a recovery phrase word: {', '.join(unknown)}")
  joined = " ".join(cleaned)
  if not _WORDLIST.check(joined):
    raise ValueError(
      "Those words fail the phrase's checksum; one of them is wrong or out of order"
    )
  return bytes(_WORDLIST.to_entropy(joined))


def derive(entropy: bytes, label: str) -> bytes:
  kdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=label.encode())
  return kdf.derive(entropy)


def backup_password_from(entropy: bytes) -> str:
  return derive(entropy, BACKUP_LABEL).hex()


def master_key_from(entropy: bytes) -> str:
  return derive(entropy, SECRETS_LABEL).hex()


@dataclass(frozen=True)
class KeyFile:
  master_key: str
  seed: bytes | None


def read_keyfile(path: Path, at: str | None = None) -> KeyFile:
  if not path.is_file():
    return KeyFile("", None)
  entry = LogTab(path).load(at=at).get(SEED_KEY)
  if entry is None:
    return KeyFile("", None)
  seed = bytes.fromhex(entry.value)
  return KeyFile(master_key_from(seed), seed)


def master_key_at(path: Path, at: str) -> str:
  return read_keyfile(path, at=at).master_key


def write_seed(path: Path, entropy: bytes, *, title: str = "Kelso Master Key") -> None:
  LogTab(path, title=title).write(SEED_KEY, entropy.hex())
  path.chmod(0o600)


def format_phrase(words: list[str]) -> str:
  rows = WORDS // 3
  cells = [f"{i + 1:>2}. {word:<10}" for i, word in enumerate(words)]
  return "\n".join("    " + "  ".join(cells[r::rows]).rstrip() for r in range(rows))


class CryptoEngine(Protocol):
  def encrypt(self, plaintext: str) -> str: ...

  def decrypt(self, ciphertext: str) -> str: ...


def crypto_from_config(config) -> CryptoEngine:
  if config.master_key:
    return FernetCryptoEngine(config.master_key)
  return MissingKeyEngine(str(config.master_keyfile))


class MissingKeyEngine:
  def __init__(self, keyfile: str):
    self._keyfile = keyfile

  def _refuse(self, _: str) -> str:
    raise ValueError(
      f"No recovery phrase in {self._keyfile}, so kelso has no key to encrypt "
      f"or decrypt secrets with. Make one with `kelso secret rekey`."
    )

  encrypt = decrypt = _refuse


class NoopCryptoEngine:
  def encrypt(self, plaintext: str) -> str:
    return plaintext

  decrypt = encrypt


class FernetCryptoEngine:
  def __init__(self, master_key: str):
    digest = hashlib.sha256(master_key.encode()).digest()
    self._fernet = Fernet(base64.urlsafe_b64encode(digest))

  def encrypt(self, plaintext: str) -> str:
    return self._fernet.encrypt(plaintext.encode()).decode()

  def decrypt(self, ciphertext: str) -> str:
    return self._fernet.decrypt(ciphertext.encode()).decode()


class SecretGenerationError(ValueError):
  pass


_ALNUM = string.ascii_letters + string.digits
# A `{directive}` or `{directive:length}` in a secret pattern: its alphabet.
_DIRECTIVES = {
  "alnum": _ALNUM,
  "password": _ALNUM + string.punctuation,
  "hex": string.digits + "abcdef",
}


def generate_secret(pattern: str) -> str:
  def expand(match: re.Match) -> str:
    keyword, _, length = match[1].strip().partition(":")
    if keyword not in _DIRECTIVES:
      raise SecretGenerationError(f"Unknown directive: {keyword}")
    alphabet = _DIRECTIVES[keyword]
    return "".join(secrets.choice(alphabet) for _ in range(int(length or 16)))

  made = re.sub(r"\{([^}]*)\}", expand, "{alnum:32}" if pattern == "auto" else pattern)
  if made == pattern:
    raise SecretGenerationError(
      "Pattern did not result in a unique secret - Did you put a literal secret in?"
    )
  return made
