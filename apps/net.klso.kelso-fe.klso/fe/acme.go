package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/caddyserver/certmagic"
	"github.com/libdns/cloudflare"
)

// CertProvider supplies server certificates for TLS termination and a client
// certificate for the embedded QUIC relay dialer.
type CertProvider interface {
	GetCertificate(*tls.ClientHelloInfo) (*tls.Certificate, error)
	ClientCertificate() (tls.Certificate, error)
	Close() error
}

// StaticCertProvider serves a PEM certificate+key pair from disk and reloads it
// automatically when either file's modification time changes.
type StaticCertProvider struct {
	certPath string
	keyPath  string

	mu      sync.RWMutex
	cert    *tls.Certificate
	certMod time.Time
	keyMod  time.Time
}

func NewStaticCertProvider(certPath, keyPath string) (*StaticCertProvider, error) {
	if certPath == "" || keyPath == "" {
		return nil, errors.New("-cert and -key are required")
	}
	p := &StaticCertProvider{
		certPath: certPath,
		keyPath:  keyPath,
	}
	if _, err := p.reload(); err != nil {
		return nil, err
	}
	return p, nil
}

func (p *StaticCertProvider) reload() (*tls.Certificate, error) {
	cInfo, err := os.Stat(p.certPath)
	if err != nil {
		return nil, fmt.Errorf("stat cert %s: %w", p.certPath, err)
	}
	kInfo, err := os.Stat(p.keyPath)
	if err != nil {
		return nil, fmt.Errorf("stat key %s: %w", p.keyPath, err)
	}
	pair, err := tls.LoadX509KeyPair(p.certPath, p.keyPath)
	if err != nil {
		return nil, fmt.Errorf("load cert/key: %w", err)
	}
	if pair.Leaf == nil && len(pair.Certificate) > 0 {
		pair.Leaf, _ = x509.ParseCertificate(pair.Certificate[0])
	}
	p.cert = &pair
	p.certMod = cInfo.ModTime()
	p.keyMod = kInfo.ModTime()
	return p.cert, nil
}

func (p *StaticCertProvider) current() (*tls.Certificate, error) {
	cInfo, cErr := os.Stat(p.certPath)
	kInfo, kErr := os.Stat(p.keyPath)

	p.mu.RLock()
	cached := p.cert
	unchanged := cErr == nil && kErr == nil &&
		cInfo.ModTime().Equal(p.certMod) &&
		kInfo.ModTime().Equal(p.keyMod)
	p.mu.RUnlock()

	if unchanged && cached != nil {
		return cached, nil
	}

	p.mu.Lock()
	defer p.mu.Unlock()
	if cErr == nil && kErr == nil &&
		cInfo.ModTime().Equal(p.certMod) &&
		kInfo.ModTime().Equal(p.keyMod) && p.cert != nil {
		return p.cert, nil
	}
	cert, err := p.reload()
	if err != nil {
		if p.cert != nil {
			return p.cert, nil
		}
		return nil, err
	}
	return cert, nil
}

func (p *StaticCertProvider) GetCertificate(*tls.ClientHelloInfo) (*tls.Certificate, error) {
	return p.current()
}

func (p *StaticCertProvider) ClientCertificate() (tls.Certificate, error) {
	c, err := p.current()
	if err != nil {
		return tls.Certificate{}, err
	}
	return *c, nil
}

func (p *StaticCertProvider) Close() error { return nil }

type ACMEConfig struct {
	Domain          string
	Email           string
	CloudflareToken string
	StorageDir      string
	CA              string
}

// ACMECertProvider obtains and renews <domain> and *.<domain> certificates via
// ACME DNS-01 using Cloudflare.
type ACMECertProvider struct {
	domain string
	cache  *certmagic.Cache
	magic  *certmagic.Config
}

func NewACMECertProvider(ctx context.Context, cfg ACMEConfig) (*ACMECertProvider, error) {
	domain := strings.TrimPrefix(normalizeHost(cfg.Domain), "*.")
	if !validHostname(domain) || !strings.Contains(domain, ".") {
		return nil, fmt.Errorf("invalid -domain %q", cfg.Domain)
	}
	token := strings.TrimSpace(cfg.CloudflareToken)
	if token == "" {
		token = strings.TrimSpace(os.Getenv("CF_DNS_API_TOKEN"))
	}
	if token == "" {
		return nil, errors.New("Cloudflare API token is required (-cloudflare-token or CF_DNS_API_TOKEN)")
	}
	storageDir := cfg.StorageDir
	if storageDir == "" {
		storageDir = "./acme"
	}
	ca := cfg.CA
	if ca == "" {
		ca = certmagic.LetsEncryptProductionCA
	}

	var magic *certmagic.Config
	cache := certmagic.NewCache(certmagic.CacheOptions{
		GetConfigForCert: func(cert certmagic.Certificate) (*certmagic.Config, error) {
			return magic, nil
		},
	})
	magic = certmagic.New(cache, certmagic.Config{
		Storage: &certmagic.FileStorage{Path: storageDir},
	})
	issuer := certmagic.NewACMEIssuer(magic, certmagic.ACMEIssuer{
		CA:                      ca,
		Email:                   cfg.Email,
		Agreed:                  true,
		DisableHTTPChallenge:    true,
		DisableTLSALPNChallenge: true,
		DNS01Solver: &certmagic.DNS01Solver{
			DNSManager: certmagic.DNSManager{
				DNSProvider: &cloudflare.Provider{
					APIToken: token,
				},
			},
		},
	})
	magic.Issuers = []certmagic.Issuer{issuer}

	if err := magic.ManageSync(ctx, []string{domain, "*." + domain}); err != nil {
		cache.Stop()
		return nil, fmt.Errorf("obtain ACME certificates for %s: %w", domain, err)
	}

	return &ACMECertProvider{
		domain: domain,
		cache:  cache,
		magic:  magic,
	}, nil
}

func (p *ACMECertProvider) GetCertificate(chi *tls.ClientHelloInfo) (*tls.Certificate, error) {
	return p.magic.GetCertificate(chi)
}

func (p *ACMECertProvider) ClientCertificate() (tls.Certificate, error) {
	if cert, err := p.magic.GetCertificate(&tls.ClientHelloInfo{ServerName: "_bouncer." + p.domain}); err == nil && cert != nil {
		return *cert, nil
	}
	cert, err := p.magic.GetCertificate(&tls.ClientHelloInfo{ServerName: p.domain})
	if err != nil {
		return tls.Certificate{}, err
	}
	if cert == nil {
		return tls.Certificate{}, fmt.Errorf("no ACME certificate available for %s", p.domain)
	}
	return *cert, nil
}

func (p *ACMECertProvider) Close() error {
	if p.cache != nil {
		p.cache.Stop()
	}
	return nil
}
