package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/pem"
	"errors"
	"fmt"
	"math/big"
	"os"
	"strings"
	"time"
)

const alpn = "bouncer/1"

func loadRoots(path string) (*x509.CertPool, error) {
	if path == "" {
		return nil, nil
	}
	pemBytes, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read roots %s: %w", path, err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(pemBytes) {
		return nil, fmt.Errorf("no PEM certificates found in %s", path)
	}
	return pool, nil
}

func parseAllowedSuffixes(raw []string) ([]string, error) {
	var out []string
	for _, entry := range raw {
		for _, part := range strings.Split(entry, ",") {
			s := strings.TrimPrefix(normalizeHost(part), ".")
			if s == "" {
				continue
			}
			if !validHostname(s) {
				return nil, fmt.Errorf("invalid allow-suffix %q", part)
			}
			out = append(out, s)
		}
	}
	return out, nil
}

func hostAllowed(host string, suffixes []string) bool {
	if len(suffixes) == 0 {
		return true
	}
	host = normalizeHost(host)
	for _, base := range suffixes {
		if host == base || strings.HasSuffix(host, "."+base) {
			return true
		}
	}
	return false
}

func filterAllowedNames(names, suffixes []string) []string {
	if len(suffixes) == 0 {
		return names
	}
	out := make([]string, 0, len(names))
	for _, name := range names {
		if hostAllowed(name, suffixes) {
			out = append(out, name)
		}
	}
	return out
}

// verifyServerCert validates a peer certificate chain for ServerAuth rather than
// ClientAuth so standard web server certificates work even without clientAuth EKU.
// Possession of the private key is already proved by TLS 1.3 CertificateVerify.
// It returns the allowed normalized DNS SANs and the earliest NotAfter in the
// verified chain.
func verifyServerCert(rawCerts [][]byte, roots *x509.CertPool, allowSuffixes []string) ([]string, time.Time, error) {
	if len(rawCerts) == 0 {
		return nil, time.Time{}, errors.New("peer presented no certificate")
	}
	leaf, err := x509.ParseCertificate(rawCerts[0])
	if err != nil {
		return nil, time.Time{}, fmt.Errorf("parse leaf certificate: %w", err)
	}
	intermediates := x509.NewCertPool()
	for _, raw := range rawCerts[1:] {
		c, err := x509.ParseCertificate(raw)
		if err != nil {
			return nil, time.Time{}, fmt.Errorf("parse intermediate certificate: %w", err)
		}
		intermediates.AddCert(c)
	}
	chains, err := leaf.Verify(x509.VerifyOptions{
		Roots:         roots,
		Intermediates: intermediates,
		KeyUsages:     []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	})
	if err != nil {
		return nil, time.Time{}, fmt.Errorf("verify server certificate: %w", err)
	}
	names := filterAllowedNames(normalizedDNSNames(leaf), allowSuffixes)
	if len(names) == 0 {
		if len(allowSuffixes) > 0 {
			return nil, time.Time{}, errors.New("certificate has no DNS SANs matching allowed suffixes")
		}
		return nil, time.Time{}, errors.New("certificate has no valid DNS SANs")
	}
	return names, earliestChainExpiry(chains), nil
}

func earliestChainExpiry(chains [][]*x509.Certificate) time.Time {
	var best time.Time
	for _, chain := range chains {
		if len(chain) == 0 {
			continue
		}
		earliest := chain[0].NotAfter
		for _, c := range chain[1:] {
			if c.NotAfter.Before(earliest) {
				earliest = c.NotAfter
			}
		}
		if best.IsZero() || earliest.After(best) {
			best = earliest
		}
	}
	return best
}

func normalizedDNSNames(cert *x509.Certificate) []string {
	seen := make(map[string]struct{}, len(cert.DNSNames))
	out := make([]string, 0, len(cert.DNSNames))
	for _, raw := range cert.DNSNames {
		name := normalizeHost(raw)
		if !validRouteName(name) {
			continue
		}
		if _, dup := seen[name]; dup {
			continue
		}
		seen[name] = struct{}{}
		out = append(out, name)
	}
	return out
}

func normalizeHost(s string) string {
	return strings.TrimSuffix(strings.ToLower(strings.TrimSpace(s)), ".")
}

func validRouteName(name string) bool {
	if strings.HasPrefix(name, "*.") {
		rest := name[2:]
		return strings.Contains(rest, ".") && validHostname(rest)
	}
	return validHostname(name)
}

// validHostname checks RFC 1123 DNS hostname label syntax (1-63 char labels of
// [a-zA-Z0-9-], starting and ending with an alphanumeric, total <= 253 bytes).
func validHostname(host string) bool {
	if len(host) == 0 || len(host) > 253 {
		return false
	}
	labelLen := 0
	for i := 0; i < len(host); i++ {
		c := host[i]
		if c == '.' {
			if labelLen == 0 || host[i-1] == '-' {
				return false
			}
			labelLen = 0
			continue
		}
		isAlnum := (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')
		if !isAlnum && c != '-' {
			return false
		}
		if labelLen == 0 && c == '-' {
			return false
		}
		labelLen++
		if labelLen > 63 {
			return false
		}
	}
	return labelLen > 0 && host[len(host)-1] != '-'
}

func validateRelayTLSFlags(pin, caPath string, roots *x509.CertPool, insecure bool) error {
	modes := 0
	if pin != "" {
		modes++
	}
	if caPath != "" || roots != nil {
		modes++
	}
	if insecure {
		modes++
	}
	if modes > 1 {
		return errors.New("only one of -relay-pin, -relay-ca, or -insecure-relay may be set")
	}
	return nil
}

func spkiPin(cert *x509.Certificate) string {
	sum := sha256.Sum256(cert.RawSubjectPublicKeyInfo)
	return hex.EncodeToString(sum[:])
}

func parsePin(s string) (string, error) {
	if s == "" {
		return "", nil
	}
	s = strings.TrimPrefix(strings.ToLower(strings.TrimSpace(s)), "sha256:")
	b, err := hex.DecodeString(s)
	if err != nil || len(b) != sha256.Size {
		return "", fmt.Errorf("invalid sha256 pin %q (expected 64 hex chars)", s)
	}
	return hex.EncodeToString(b), nil
}

// loadOrGenerateRelayCert loads a CA-signed cert+key pair when certPath is set.
// When certPath is empty and keyPath is set, it loads or generates a persistent
// ECDSA key at keyPath and mints a self-signed cert from it so the SPKI pin stays
// identical across restarts. When both are empty, an in-memory key is used.
func loadOrGenerateRelayCert(certPath, keyPath string) (tls.Certificate, string, error) {
	if certPath != "" {
		if keyPath == "" {
			return tls.Certificate{}, "", errors.New("-key is required when -cert is set")
		}
		cert, err := tls.LoadX509KeyPair(certPath, keyPath)
		if err != nil {
			return tls.Certificate{}, "", err
		}
		leaf, err := x509.ParseCertificate(cert.Certificate[0])
		if err != nil {
			return tls.Certificate{}, "", err
		}
		return cert, spkiPin(leaf), nil
	}

	var key *ecdsa.PrivateKey
	var err error
	if keyPath != "" {
		key, err = loadOrCreateRelayKey(keyPath)
	} else {
		key, err = ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	}
	if err != nil {
		return tls.Certificate{}, "", err
	}
	return selfSignedFromKey(key)
}

func loadOrCreateRelayKey(path string) (*ecdsa.PrivateKey, error) {
	data, err := os.ReadFile(path)
	if err == nil {
		block, _ := pem.Decode(data)
		if block == nil {
			return nil, fmt.Errorf("no PEM block found in %s", path)
		}
		if k, err := x509.ParseECPrivateKey(block.Bytes); err == nil {
			return k, nil
		}
		kAny, err := x509.ParsePKCS8PrivateKey(block.Bytes)
		if err != nil {
			return nil, fmt.Errorf("parse private key %s: %w", path, err)
		}
		k, ok := kAny.(*ecdsa.PrivateKey)
		if !ok {
			return nil, fmt.Errorf("%s is not an ECDSA private key", path)
		}
		return k, nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return nil, fmt.Errorf("read %s: %w", path, err)
	}

	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	der, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		return nil, err
	}
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: der})
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return nil, fmt.Errorf("create %s: %w", path, err)
	}
	if _, err := f.Write(pemBytes); err != nil {
		_ = f.Close()
		_ = os.Remove(path)
		return nil, fmt.Errorf("write %s: %w", path, err)
	}
	if err := f.Close(); err != nil {
		_ = os.Remove(path)
		return nil, fmt.Errorf("close %s: %w", path, err)
	}
	return key, nil
}

func selfSignedFromKey(key *ecdsa.PrivateKey) (tls.Certificate, string, error) {
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 128))
	if err != nil {
		return tls.Certificate{}, "", err
	}
	now := time.Now()
	tmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject:      pkix.Name{CommonName: "bouncer-relay"},
		NotBefore:    now.Add(-time.Hour),
		NotAfter:     now.Add(10 * 365 * 24 * time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		return tls.Certificate{}, "", err
	}
	leaf, err := x509.ParseCertificate(der)
	if err != nil {
		return tls.Certificate{}, "", err
	}
	return tls.Certificate{
		Certificate: [][]byte{der},
		PrivateKey:  key,
		Leaf:        leaf,
	}, spkiPin(leaf), nil
}
