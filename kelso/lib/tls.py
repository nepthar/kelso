import hashlib
import ipaddress
import ssl
import subprocess
from pathlib import Path


def certificate(
  folder: Path, host: str, *, days: int = 2, subject: str = "Kelso setup"
) -> tuple[Path, Path]:
  try:
    ipaddress.ip_address(host)
    name = f"IP:{host}"
  except ValueError:
    name = f"DNS:{host}"
  cert, key = folder / "cert.pem", folder / "key.pem"
  command = ["openssl", "req", "-x509", "-newkey", "ec", "-nodes", "-days", str(days)]
  command += ["-pkeyopt", "ec_paramgen_curve:prime256v1"]
  command += ["-subj", f"/CN={subject}", "-addext", f"subjectAltName={name}"]
  command += ["-keyout", str(key), "-out", str(cert)]
  result = subprocess.run(command, capture_output=True, text=True)
  if result.returncode:
    raise RuntimeError(f"openssl could not make a certificate: {result.stderr}")
  return cert, key


def fingerprint(cert: Path) -> str:
  der = ssl.PEM_cert_to_DER_cert(cert.read_text())
  return hashlib.sha256(der).hexdigest()
