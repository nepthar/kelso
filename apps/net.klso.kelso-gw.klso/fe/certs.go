package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"maps"
	"math/big"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/caddyserver/certmagic"
	"github.com/libdns/cloudflare"
	"github.com/libdns/libdns"
	"github.com/mholt/acmez/v3/acme"
	"go.uber.org/zap"
	"go.uber.org/zap/zapcore"
)

// certs answers every TLS handshake: an ACME certificate when one covers the
// name, else the admin page's self-signed one.
type certs struct {
	admin tls.Certificate

	mu      sync.Mutex
	ctx     context.Context
	magic   *certmagic.Config
	cache   *certmagic.Cache
	issuer  *certmagic.ACMEIssuer // nil when self-signed
	storage string
	dns     dnsByDomain
	errs    map[string]string   // every name kept, with its last error
	managed map[string]*attempt // the last attempt at each name

	registering    sync.Mutex
	accountProblem string // why the CA has given no account yet
}

type attempt struct {
	stop    context.CancelFunc
	running bool
}

type acmeSettings struct {
	email, ca, storage string
	selfSigned         bool
}

// dnsByDomain writes each DNS-01 record with the token of the domain it is for.
type dnsByDomain struct {
	mu     sync.Mutex
	tokens map[string]string // by domain
}

// set returns the domains that had another token before.
func (d *dnsByDomain) set(tokens map[string]string) []string {
	d.mu.Lock()
	defer d.mu.Unlock()
	var changed []string
	for domain, token := range tokens {
		if old, had := d.tokens[domain]; had && old != token {
			changed = append(changed, domain)
		}
	}
	d.tokens = tokens
	return changed
}

// domainOf is the domain whose token writes name's records.
func (d *dnsByDomain) domainOf(name string) string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return domainOf(slices.Collect(maps.Keys(d.tokens)), strings.TrimPrefix(name, "*."))
}

// provider writes with the token of the one domain every record is under.
func (d *dnsByDomain) provider(zone string, recs []libdns.Record) (*cloudflare.Provider, error) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if len(recs) == 0 {
		return nil, errors.New("no DNS record to write")
	}
	domains := slices.Collect(maps.Keys(d.tokens))
	var domain string
	for i, rec := range recs {
		// A resolver may answer with the zone's name in another case.
		name := strings.ToLower(strings.TrimSuffix(libdns.AbsoluteName(rec.RR().Name, zone), "."))
		found := domainOf(domains, strings.TrimPrefix(name, "_acme-challenge."))
		if found == "" {
			return nil, fmt.Errorf("%s is under none of the gateway's domains, so there is no DNS token to write it with", name)
		}
		if i > 0 && found != domain {
			return nil, fmt.Errorf("%s is under %s and another record under %s: they are written with different DNS tokens", name, found, domain)
		}
		domain = found
	}
	return &cloudflare.Provider{APIToken: d.tokens[domain]}, nil
}

func (d *dnsByDomain) AppendRecords(ctx context.Context, zone string, recs []libdns.Record) ([]libdns.Record, error) {
	p, err := d.provider(zone, recs)
	if err != nil {
		return nil, err
	}
	return p.AppendRecords(ctx, zone, recs)
}

func (d *dnsByDomain) DeleteRecords(ctx context.Context, zone string, recs []libdns.Record) ([]libdns.Record, error) {
	p, err := d.provider(zone, recs)
	if err != nil {
		return nil, err
	}
	return p.DeleteRecords(ctx, zone, recs)
}

type certStatus struct {
	Name      string `json:"name"`
	Ready     bool   `json:"ready"`
	Issuer    string `json:"issuer"`
	NotBefore string `json:"not_before"`
	NotAfter  string `json:"not_after"`
	Error     string `json:"error"`
}

func newCerts(dir string) (*certs, error) {
	admin, err := adminCertificate(dir)
	if err != nil {
		return nil, err
	}
	return &certs{admin: admin, errs: map[string]string{}, managed: map[string]*attempt{}}, nil
}

// adminCertificate loads the self-signed certificate kept in dir, or makes one.
func adminCertificate(dir string) (tls.Certificate, error) {
	certFile, keyFile := filepath.Join(dir, "admin.crt"), filepath.Join(dir, "admin.key")
	if c, err := tls.LoadX509KeyPair(certFile, keyFile); err == nil && c.Leaf != nil && time.Now().Before(c.Leaf.NotAfter) {
		return c, nil
	}
	certPEM, keyPEM, err := selfSigned("Kelso Gateway admin")
	if err != nil {
		return tls.Certificate{}, err
	}
	if err := os.WriteFile(keyFile, keyPEM, 0o600); err != nil {
		return tls.Certificate{}, fmt.Errorf("cannot keep the admin page's certificate: %w", err)
	}
	if err := os.WriteFile(certFile, certPEM, 0o644); err != nil {
		return tls.Certificate{}, fmt.Errorf("cannot keep the admin page's certificate: %w", err)
	}
	return tls.X509KeyPair(certPEM, keyPEM)
}

func selfSigned(cn string) (certPEM, keyPEM []byte, err error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, nil, err
	}
	serial, err := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 127))
	if err != nil {
		return nil, nil, err
	}
	now := time.Now()
	tmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject:      pkix.Name{CommonName: cn},
		NotBefore:    now.Add(-time.Hour),
		NotAfter:     now.AddDate(10, 0, 0),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
	if err != nil {
		return nil, nil, err
	}
	keyDER, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		return nil, nil, err
	}
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}),
		pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER}), nil
}

// start makes ready to get certificates, for the names manage is given. A name
// without a certificate yet gets the admin one.
func (c *certs) start(ctx context.Context, s acmeSettings) error {
	ca := s.ca
	if ca == "" {
		ca = certmagic.LetsEncryptProductionCA
	}
	logger := certLogger()
	var magic *certmagic.Config
	cache := certmagic.NewCache(certmagic.CacheOptions{
		Logger:           logger,
		GetConfigForCert: func(certmagic.Certificate) (*certmagic.Config, error) { return magic, nil },
	})
	magic = certmagic.New(cache, certmagic.Config{
		Storage: &certmagic.FileStorage{Path: s.storage},
		OnEvent: c.onEvent,
		Logger:  logger,
	})
	var issuer *certmagic.ACMEIssuer
	if s.selfSigned {
		self, err := newSelfIssuer()
		if err != nil {
			return err
		}
		magic.Issuers = []certmagic.Issuer{self}
	} else {
		issuer = certmagic.NewACMEIssuer(magic, certmagic.ACMEIssuer{
			CA:                      ca,
			Email:                   s.email,
			Agreed:                  true,
			DisableHTTPChallenge:    true,
			DisableTLSALPNChallenge: true,
			Logger:                  logger,
			DNS01Solver: &certmagic.DNS01Solver{
				DNSManager: certmagic.DNSManager{DNSProvider: &c.dns},
			},
		})
		// NewACMEIssuer defaults TestCA to Let's Encrypt Staging when CA is
		// Production; Staging fails accounturi-pinned CAA records on every retry.
		issuer.TestCA = ""
		magic.Issuers = []certmagic.Issuer{issuer}
	}
	go func() {
		<-ctx.Done()
		cache.Stop()
	}()

	c.mu.Lock()
	c.ctx, c.magic, c.cache, c.issuer, c.storage = ctx, magic, cache, issuer, s.storage
	c.mu.Unlock()
	if issuer != nil {
		go c.keepRegistering(ctx)
	}
	return nil
}

func (c *certs) keepRegistering(ctx context.Context) {
	for c.register(ctx) != nil {
		select {
		case <-ctx.Done():
			return
		case <-time.After(accountRetry):
		}
	}
}

const (
	accountRetry   = time.Minute
	accountTimeout = 30 * time.Second
)

// register gets the ACME account before any certificate is ordered: a
// domain's CAA record has to name the account first. certmagic only registers
// while ordering, so the account is stored here as certmagic stores its own.
func (c *certs) register(ctx context.Context) error {
	c.registering.Lock()
	defer c.registering.Unlock()
	c.mu.Lock()
	magic, issuer, storage := c.magic, c.issuer, c.storage
	c.mu.Unlock()
	if issuer == nil {
		return nil
	}
	// A CA that never answers would otherwise hold every order behind this one.
	ctx, cancel := context.WithTimeout(ctx, accountTimeout)
	defer cancel()
	err := func() error {
		// certmagic may have registered it while ordering.
		if readAccount(storage, issuer) != "" {
			return nil
		}
		key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
		if err != nil {
			return err
		}
		email := strings.ToLower(strings.TrimSpace(issuer.Email))
		account, err := (&acme.Client{Directory: issuer.CA}).NewAccount(ctx, acme.Account{
			Contact:              []string{"mailto:" + email},
			TermsOfServiceAgreed: true,
			PrivateKey:           key,
		})
		if err != nil {
			return err
		}
		reg, err := json.MarshalIndent(account, "", "\t")
		if err != nil {
			return err
		}
		keyPEM, err := certmagic.PEMEncodePrivateKey(key)
		if err != nil {
			return err
		}
		user, _, _ := strings.Cut(email, "@")
		safe := certmagic.StorageKeys.Safe
		file := path.Join("acme", safe(issuer.IssuerKey()), "users", safe(email), safe(user))
		// The key first: readAccount takes the other file to mean both are there.
		if err := magic.Storage.Store(ctx, file+".key", keyPEM); err != nil {
			return err
		}
		return magic.Storage.Store(ctx, file+".json", reg)
	}()
	c.mu.Lock()
	defer c.mu.Unlock()
	c.accountProblem = ""
	if err != nil {
		c.accountProblem = err.Error()
	}
	return err
}

// selfIssued is whether the gateway issues its own certificates. Then there is
// no CA for a CAA record to name.
func (c *certs) selfIssued() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.magic != nil && c.issuer == nil
}

// certLogger writes readable times: certmagic's own are seconds since 1970.
func certLogger() *zap.Logger {
	conf := zap.NewProductionEncoderConfig()
	conf.EncodeTime = zapcore.RFC3339TimeEncoder
	return zap.New(zapcore.NewCore(zapcore.NewConsoleEncoder(conf), zapcore.Lock(os.Stderr), zap.InfoLevel))
}

// manage keeps these names issued and renewed, and stops renewing any other.
// A new name is tried once: a CA allows few failures. One still without a
// certificate, or whose renewal failed, is tried again when its domain's token
// changes, or by retry. certmagic renews what is held without being asked.
func (c *certs) manage(names []string, dnsTokens map[string]string) {
	retoken := c.dns.set(dnsTokens)
	domains := slices.Collect(maps.Keys(dnsTokens))
	want := make(map[string]bool, len(names))
	for _, n := range names {
		want[n] = true
	}

	c.mu.Lock()
	cache := c.cache
	if cache == nil {
		c.mu.Unlock()
		return
	}
	var gone []certmagic.SubjectIssuer
	for n := range c.errs {
		if !want[n] {
			delete(c.errs, n)
			c.managed[n].stop()
			delete(c.managed, n)
			gone = append(gone, certmagic.SubjectIssuer{Subject: n})
		}
	}
	for n := range want {
		a := c.managed[n]
		if a != nil && slices.Contains(retoken, domainOf(domains, strings.TrimPrefix(n, "*."))) {
			if _, ready := current(cache.AllMatchingCertificates(n), n); !ready || c.errs[n] != "" {
				a.stop()
				a = nil
			}
		}
		if a == nil {
			c.try(n)
		}
	}
	c.mu.Unlock()
	if len(gone) > 0 {
		cache.RemoveManaged(gone)
	}
}

// retry tries each of domain's names without a certificate, or whose renewal
// failed, once more, unless it still is being tried.
func (c *certs) retry(domain string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for n, a := range c.managed {
		// Not a name under a domain under it: that one's CAA record was not checked.
		if c.dns.domainOf(n) != domain {
			continue
		}
		if _, ready := current(c.cache.AllMatchingCertificates(n), n); (!ready || c.errs[n] != "") && !a.running {
			c.try(n)
		}
	}
}

// try starts one attempt at name. The caller holds c.mu.
func (c *certs) try(name string) {
	ctx, stop := context.WithCancel(c.ctx)
	a := &attempt{stop: stop, running: true}
	c.managed[name], c.errs[name] = a, ""
	magic, cache := c.magic, c.cache
	go func() {
		defer stop()
		var err error
		if _, ready := current(cache.AllMatchingCertificates(name), name); ready {
			// ManageSync ignores a certificate already in the cache; renew in
			// place so handshakes keep serving the current one meanwhile.
			if err = magic.RenewCertSync(ctx, name, false); err == nil {
				_, err = magic.CacheManagedCertificate(ctx, name)
			}
		} else {
			// ManageSync does nothing for a certificate in the cache, even an expired
			// one. Out of the cache, it is loaded from storage and renewed.
			cache.RemoveManaged([]certmagic.SubjectIssuer{{Subject: name}})
			// Its failure is in the status. A certificate in storage needs no account.
			c.register(ctx)
			// Not ManageAsync, which goes on trying for days.
			err = magic.ManageSync(ctx, []string{name})
		}
		c.mu.Lock()
		defer c.mu.Unlock()
		a.running = false
		// cert_failed carries the CA's own words, but only a CA's failure sends it.
		if err != nil && c.managed[name] == a && c.errs[name] == "" {
			c.errs[name] = err.Error()
		}
	}()
}

func (c *certs) onEvent(ctx context.Context, event string, data map[string]any) error {
	name, _ := data["identifier"].(string)
	c.mu.Lock()
	defer c.mu.Unlock()
	if _, kept := c.errs[name]; !kept {
		return nil
	}
	switch event {
	case "cert_failed":
		// A stopped attempt says nothing of the one that took its place.
		if err, ok := data["error"].(error); ok && ctx.Err() == nil {
			c.errs[name] = err.Error()
		}
	case "cert_obtained":
		c.errs[name] = ""
	}
	return nil
}

// get returns the certificate kept for exactly name, when one is valid now.
func (c *certs) get(name string) (certmagic.Certificate, bool) {
	c.mu.Lock()
	cache := c.cache
	c.mu.Unlock()
	if cache == nil {
		return certmagic.Certificate{}, false
	}
	return current(cache.AllMatchingCertificates(name), name)
}

// problem is the last error getting the certificate for name, if any.
func (c *certs) problem(name string) string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.errs[name]
}

func (c *certs) forHello(hello *tls.ClientHelloInfo) (*tls.Certificate, error) {
	c.mu.Lock()
	cache := c.cache
	c.mu.Unlock()
	if cache != nil && hello.ServerName != "" {
		if cert, ok := current(cache.AllMatchingCertificates(normalizeHost(hello.ServerName)), ""); ok {
			return &cert.Certificate, nil
		}
	}
	return &c.admin, nil
}

// current picks the certificate valid now that lasts longest, for exactly
// name when it is given.
func current(certs []certmagic.Certificate, name string) (certmagic.Certificate, bool) {
	now := time.Now()
	var best certmagic.Certificate
	for _, cert := range certs {
		if cert.Leaf == nil || now.Before(cert.Leaf.NotBefore) || now.After(cert.Leaf.NotAfter) {
			continue
		}
		if (name == "" || slices.Contains(cert.Names, name)) && (best.Leaf == nil || cert.Leaf.NotAfter.After(best.Leaf.NotAfter)) {
			best = cert
		}
	}
	return best, best.Leaf != nil
}

func (c *certs) status() (account, accountProblem string, list []certStatus) {
	c.mu.Lock()
	if c.magic == nil {
		c.mu.Unlock()
		return "", "", []certStatus{}
	}
	storage, issuer, cache := c.storage, c.issuer, c.cache
	errs := maps.Clone(c.errs)
	accountProblem = c.accountProblem
	c.mu.Unlock()

	account = readAccount(storage, issuer)
	out := make([]certStatus, 0, len(errs))
	for _, name := range slices.Sorted(maps.Keys(errs)) {
		s := certStatus{Name: name, Error: errs[name]}
		if cert, ok := current(cache.AllMatchingCertificates(name), name); ok {
			s.Ready, s.Issuer = true, cert.Leaf.Issuer.CommonName
			s.NotBefore = cert.Leaf.NotBefore.UTC().Format(time.RFC3339)
			s.NotAfter = cert.Leaf.NotAfter.UTC().Format(time.RFC3339)
		}
		out = append(out, s)
	}
	return account, accountProblem, out
}

// readAccount is the URL of the ACME account certmagic stored for this email.
// It is read each time: certmagic replaces an account the CA has forgotten,
// and other emails' accounts stay in storage.
func readAccount(storage string, issuer *certmagic.ACMEIssuer) string {
	if issuer == nil {
		return ""
	}
	safe := certmagic.StorageKeys.Safe
	pattern := filepath.Join(storage, "acme", safe(issuer.IssuerKey()), "users", safe(issuer.Email), "*.json")
	files, _ := filepath.Glob(pattern)
	for _, f := range files {
		var reg struct {
			Location string `json:"location"`
		}
		if b, err := os.ReadFile(f); err == nil && json.Unmarshal(b, &reg) == nil && reg.Location != "" {
			return reg.Location
		}
	}
	return ""
}

// directory is the CA's ACME directory, which names it for CAA records.
func (c *certs) directory() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.issuer == nil {
		return ""
	}
	return c.issuer.CA
}
