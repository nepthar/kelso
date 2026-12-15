package tunnel

import (
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"fmt"
	"strings"
)

// SPKIPin is the hex SHA-256 of a certificate's public key, as the relay logs
// it after "pin=sha256:".
func SPKIPin(cert *x509.Certificate) string {
	sum := sha256.Sum256(cert.RawSubjectPublicKeyInfo)
	return hex.EncodeToString(sum[:])
}

// ParsePin accepts "sha256:<hex>" or bare hex and returns the hex.
func ParsePin(s string) (string, error) {
	s = strings.TrimPrefix(strings.ToLower(strings.TrimSpace(s)), "sha256:")
	b, err := hex.DecodeString(s)
	if err != nil || len(b) != sha256.Size {
		return "", fmt.Errorf("relay pin %q is not sha256: followed by 64 hex characters; copy it from the relay's \"relay listening\" log line", s)
	}
	return hex.EncodeToString(b), nil
}
