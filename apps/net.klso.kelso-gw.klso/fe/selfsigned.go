package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"time"

	"github.com/caddyserver/certmagic"
)

// selfIssuer stands in for a public CA when GW_SELF_SIGNED is 1, to test a
// gateway without a real domain. The manifest leaves that variable out on
// purpose. certmagic keeps and renews what it issues like any other certificate.
type selfIssuer struct{ key *ecdsa.PrivateKey }

func newSelfIssuer() (*selfIssuer, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	return &selfIssuer{key}, err
}

func (*selfIssuer) IssuerKey() string { return "self-signed" }

func (i *selfIssuer) Issue(_ context.Context, req *x509.CertificateRequest) (*certmagic.IssuedCertificate, error) {
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 127))
	if err != nil {
		return nil, err
	}
	now := time.Now()
	// The issuer's own certificate is never kept or shown to anyone, so there is
	// nothing a browser could be told to trust for other names.
	issuer := &x509.Certificate{Subject: pkix.Name{CommonName: "Kelso Gateway, self-signed"}}
	der, err := x509.CreateCertificate(rand.Reader, &x509.Certificate{
		SerialNumber: serial,
		Subject:      pkix.Name{CommonName: req.DNSNames[0]},
		DNSNames:     req.DNSNames,
		NotBefore:    now.Add(-time.Hour),
		NotAfter:     now.AddDate(1, 0, 0),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}, issuer, req.PublicKey, i.key)
	if err != nil {
		return nil, err
	}
	return &certmagic.IssuedCertificate{Certificate: pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})}, nil
}
