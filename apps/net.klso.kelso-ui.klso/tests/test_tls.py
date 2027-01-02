import ipaddress

import tls
from cryptography import x509


def test_ensure_generates_reuses_and_regenerates_certificate(tmp_path, monkeypatch):
  monkeypatch.setenv("TLS_DOMAIN", "kelso.local")
  monkeypatch.setattr(tls.socket, "gethostname", lambda: "box")

  cert_path, key_path = tls.ensure(tmp_path)
  assert cert_path.is_file() and key_path.is_file()
  assert key_path.stat().st_mode & 0o777 == 0o600

  loaded = x509.load_pem_x509_certificate(cert_path.read_bytes())
  bc = loaded.extensions.get_extension_for_class(x509.BasicConstraints)
  assert bc.critical and bc.value.ca is False
  san = loaded.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
  assert set(san.get_values_for_type(x509.DNSName)) == {
    "kelso.local",
    "box",
    "localhost",
  }
  assert set(san.get_values_for_type(x509.IPAddress)) == {
    ipaddress.ip_address("127.0.0.1"),
    ipaddress.ip_address("::1"),
  }

  # Same names: reuses existing cert without regenerating.
  first_bytes = cert_path.read_bytes()
  tls.ensure(tmp_path)
  assert cert_path.read_bytes() == first_bytes

  # New domain: regenerates to cover it.
  monkeypatch.setenv("TLS_DOMAIN", "new.local")
  tls.ensure(tmp_path)
  updated = x509.load_pem_x509_certificate(cert_path.read_bytes())
  san = updated.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
  assert "new.local" in san.get_values_for_type(x509.DNSName)

  # Corrupt PEM: regenerates cleanly.
  cert_path.write_bytes(b"not a pem")
  tls.ensure(tmp_path)
  x509.load_pem_x509_certificate(cert_path.read_bytes())
