"""The admin page's self-signed certificate, made once and kept.

Traefik otherwise makes its own on every start, and a browser's exception is
for one certificate.
"""

import datetime
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

VALID_DAYS = 3650


def ensure(directory: Path, name: str) -> None:
  """Writes cert.pem and key.pem into `directory` unless both are there."""
  cert, key = directory / "cert.pem", directory / "key.pem"
  if cert.exists() and key.exists():
    return
  directory.mkdir(parents=True, exist_ok=True)
  private = ec.generate_private_key(ec.SECP256R1())
  subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
  now = datetime.datetime.now(datetime.UTC)
  signed = (
    x509.CertificateBuilder()
    .subject_name(subject)
    .issuer_name(subject)
    .public_key(private.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - datetime.timedelta(minutes=5))
    .not_valid_after(now + datetime.timedelta(days=VALID_DAYS))
    .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
    .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    .sign(private, hashes.SHA256())
  )
  key.write_bytes(
    private.private_bytes(
      serialization.Encoding.PEM,
      serialization.PrivateFormat.PKCS8,
      serialization.NoEncryption(),
    )
  )
  key.chmod(0o600)
  cert.write_bytes(signed.public_bytes(serialization.Encoding.PEM))
