package relay

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"errors"
	"fmt"
	"math/big"
	"slices"
	"strings"
	"time"

	"github.com/nepthar/kelso/bouncer/sni"
)

// verifyHomeCert checks a home's certificate for ServerAuth rather than
// ClientAuth, so ordinary web server certificates work. TLS 1.3 has already
// proved the home holds the key. It returns the certificate's names and when
// the chain expires.
func verifyHomeCert(rawCerts [][]byte, roots *x509.CertPool, suffixes []string) ([]string, time.Time, error) {
	if len(rawCerts) == 0 {
		return nil, time.Time{}, errors.New("no certificate presented")
	}
	leaf, err := x509.ParseCertificate(rawCerts[0])
	if err != nil {
		return nil, time.Time{}, fmt.Errorf("parse certificate: %w", err)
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
		return nil, time.Time{}, fmt.Errorf("verify certificate: %w", err)
	}
	var names []string
	for _, raw := range leaf.DNSNames {
		if n := sni.Normalize(raw); sni.ValidName(n) && !slices.Contains(names, n) {
			names = append(names, n)
		}
	}
	if !slices.ContainsFunc(names, func(n string) bool { return allowed(n, suffixes) }) {
		return nil, time.Time{}, errors.New("certificate has no name this relay accepts")
	}
	return names, chainExpiry(chains), nil
}

func chainExpiry(chains [][]*x509.Certificate) time.Time {
	var best time.Time
	for _, chain := range chains {
		earliest := chain[0].NotAfter
		for _, c := range chain[1:] {
			if c.NotAfter.Before(earliest) {
				earliest = c.NotAfter
			}
		}
		if earliest.After(best) {
			best = earliest
		}
	}
	return best
}

func allowed(name string, suffixes []string) bool {
	if len(suffixes) == 0 {
		return true
	}
	name = strings.TrimPrefix(name, "*.")
	for _, s := range suffixes {
		if name == s || strings.HasSuffix(name, "."+s) {
			return true
		}
	}
	return false
}

// covers reports whether a certificate with these names is valid for name.
func covers(certNames []string, name string) bool {
	for _, c := range certNames {
		if c == name || !strings.HasPrefix(name, "*.") && sni.Matches(c, name) {
			return true
		}
	}
	return false
}

// ParseSuffixes reads comma-separated suffixes such as ".example.com". It
// refuses a list with no domain, which would otherwise mean any name.
func ParseSuffixes(raw string) ([]string, error) {
	var out []string
	for part := range strings.SplitSeq(raw, ",") {
		s := strings.TrimPrefix(sni.Normalize(part), ".")
		if s == "" {
			continue
		}
		if !sni.ValidHostname(s) {
			return nil, fmt.Errorf("-allow-suffix %q is not a domain", part)
		}
		out = append(out, s)
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("-allow-suffix %q holds no domain; give one, such as example.com, or leave the flag out to let homes with the key register any name", raw)
	}
	return out, nil
}

// selfSigned makes the relay a throwaway certificate: homes know it by the key.
func selfSigned() (tls.Certificate, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return tls.Certificate{}, err
	}
	now := time.Now()
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1),
		Subject:      pkix.Name{CommonName: "bouncer-relay"},
		NotBefore:    now.Add(-time.Hour),
		NotAfter:     now.Add(10 * 365 * 24 * time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		return tls.Certificate{}, err
	}
	return tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}, nil
}
