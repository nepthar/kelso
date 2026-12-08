import datetime
import ipaddress
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

VALID_DAYS = 365
RENEW_BEFORE_DAYS = 30


def names():
  admin = urlsplit(os.environ.get("GW_ADMIN_URL", "")).hostname or ""
  found = [admin, socket.gethostname(), "localhost", "127.0.0.1", "::1"]
  return list(dict.fromkeys(name for name in found if name))


def _entry(name):
  try:
    return x509.IPAddress(ipaddress.ip_address(name))
  except ValueError:
    return x509.DNSName(name)


def ensure(directory):
  folder = Path(directory)
  folder.mkdir(parents=True, exist_ok=True)
  cert, key = folder / "cert.pem", folder / "key.pem"
  wanted = names()
  if cert.exists() and key.exists() and _covers(cert, wanted):
    return cert, key
  _generate(cert, key, wanted)
  return cert, key


def _covers(cert, wanted):
  try:
    loaded = x509.load_pem_x509_certificate(cert.read_bytes())
    san = loaded.extensions.get_extension_for_class(x509.SubjectAlternativeName)
  except Exception:
    return False
  cutoff = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
    days=RENEW_BEFORE_DAYS
  )
  if loaded.not_valid_after_utc <= cutoff:
    return False
  return {_entry(name) for name in wanted} <= set(san.value)


def _generate(cert, key, wanted):
  private = ec.generate_private_key(ec.SECP256R1())
  subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, wanted[0])])
  now = datetime.datetime.now(datetime.UTC)
  alt = [_entry(name) for name in wanted]
  builder = (
    x509.CertificateBuilder()
    .subject_name(subject)
    .issuer_name(subject)
    .public_key(private.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - datetime.timedelta(minutes=5))
    .not_valid_after(now + datetime.timedelta(days=VALID_DAYS))
    .add_extension(x509.SubjectAlternativeName(alt), critical=False)
    .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
  )
  signed = builder.sign(private, hashes.SHA256())

  key_bytes = private.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
  )
  tmp_key = key.with_suffix(".pem.tmp")
  fd = os.open(tmp_key, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
  with os.fdopen(fd, "wb") as f:
    f.write(key_bytes)
  os.replace(tmp_key, key)

  tmp_cert = cert.with_suffix(".pem.tmp")
  tmp_cert.write_bytes(signed.public_bytes(serialization.Encoding.PEM))
  os.replace(tmp_cert, cert)


if __name__ == "__main__":
  ensure(sys.argv[1])
