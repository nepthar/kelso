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
	"io"
	"maps"
	"math/big"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/caddyserver/certmagic"
	"github.com/libdns/cloudflare"
	"github.com/libdns/libdns"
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
	errs    map[string]string             // every name kept, with its last error
	managed map[string]context.CancelFunc // the names certmagic took
	caaName string                        // the CA's identity in CAA records, once read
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
	Name     string `json:"name"`
	Ready    bool   `json:"ready"`
	Issuer   string `json:"issuer"`
	NotAfter string `json:"not_after"`
	Error    string `json:"error"`
}

func newCerts(dir string) (*certs, error) {
	admin, err := adminCertificate(dir)
	if err != nil {
		return nil, err
	}
	return &certs{admin: admin, errs: map[string]string{}, managed: map[string]context.CancelFunc{}}, nil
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
// without a certificate yet gets the admin one, and certmagic keeps retrying.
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
		go c.discoverCAAIssuer(ctx)
	}
	return nil
}

// selfIssued is whether the gateway issues its own certificates. Then there is
// no CA for a CAA record to name.
func (c *certs) selfIssued() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.magic != nil && c.issuer == nil
}

func (c *certs) discoverCAAIssuer(ctx context.Context) {
	wait := 5 * time.Second
	for {
		if _, err := c.caaIssuer(ctx); err == nil || ctx.Err() != nil {
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(wait):
			wait = min(wait*2, time.Minute)
		}
	}
}

// certLogger writes readable times: certmagic's own are seconds since 1970.
func certLogger() *zap.Logger {
	conf := zap.NewProductionEncoderConfig()
	conf.EncodeTime = zapcore.RFC3339TimeEncoder
	return zap.New(zapcore.NewCore(zapcore.NewConsoleEncoder(conf), zapcore.Lock(os.Stderr), zap.InfoLevel))
}

// manage keeps these names issued and renewed, and stops renewing any other.
// A name still without a certificate, or whose renewal failed, starts over
// when its domain's token changes: certmagic may be hours from its next try.
func (c *certs) manage(names []string, dnsTokens map[string]string) {
	retoken := c.dns.set(dnsTokens)
	domains := slices.Collect(maps.Keys(dnsTokens))
	want := make(map[string]bool, len(names))
	for _, n := range names {
		want[n] = true
	}

	c.mu.Lock()
	magic, ctx, cache := c.magic, c.ctx, c.cache
	if magic == nil {
		c.mu.Unlock()
		return
	}
	type added struct {
		name string
		ctx  context.Context
	}
	var fresh []added
	var gone []certmagic.SubjectIssuer
	var cancels []context.CancelFunc
	for n := range c.errs {
		if !want[n] {
			delete(c.errs, n)
			if stop := c.managed[n]; stop != nil {
				cancels = append(cancels, stop)
			}
			delete(c.managed, n)
			gone = append(gone, certmagic.SubjectIssuer{Subject: n})
		}
	}
	for n := range want {
		if stop := c.managed[n]; stop != nil && slices.Contains(retoken, domainOf(domains, strings.TrimPrefix(n, "*."))) {
			if _, ready := current(cache.AllMatchingCertificates(n), n); !ready || c.errs[n] != "" {
				cancels = append(cancels, stop)
				delete(c.managed, n)
			}
		}
		if c.managed[n] == nil {
			nctx, stop := context.WithCancel(ctx)
			c.managed[n] = stop
			c.errs[n] = ""
			fresh = append(fresh, added{name: n, ctx: nctx})
		}
	}
	c.mu.Unlock()
	for _, stop := range cancels {
		stop()
	}
	if len(gone) > 0 {
		cache.RemoveManaged(gone)
	}
	for _, a := range fresh {
		_ = magic.ManageAsync(a.ctx, []string{a.name})
	}
}

func (c *certs) onEvent(_ context.Context, event string, data map[string]any) error {
	name, _ := data["identifier"].(string)
	c.mu.Lock()
	defer c.mu.Unlock()
	if _, kept := c.errs[name]; !kept {
		return nil
	}
	switch event {
	case "cert_failed":
		if err, ok := data["error"].(error); ok {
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

func (c *certs) status() (string, []certStatus) {
	c.mu.Lock()
	if c.magic == nil {
		c.mu.Unlock()
		return "", []certStatus{}
	}
	storage, issuer, cache := c.storage, c.issuer, c.cache
	errs := maps.Clone(c.errs)
	c.mu.Unlock()

	account := readAccount(storage, issuer)
	out := make([]certStatus, 0, len(errs))
	for _, name := range slices.Sorted(maps.Keys(errs)) {
		s := certStatus{Name: name, Error: errs[name]}
		if cert, ok := current(cache.AllMatchingCertificates(name), name); ok {
			s.Ready, s.Issuer = true, cert.Leaf.Issuer.CommonName
			s.NotAfter = cert.Leaf.NotAfter.UTC().Format(time.RFC3339)
		}
		out = append(out, s)
	}
	return account, out
}

func (c *certs) acmeAccount() string {
	c.mu.Lock()
	if c.magic == nil {
		c.mu.Unlock()
		return ""
	}
	storage, issuer := c.storage, c.issuer
	c.mu.Unlock()
	return readAccount(storage, issuer)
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

func (c *certs) knownIssuer() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.caaName
}

// caaIssuer reads the name CAA records use for the CA from its ACME
// directory, once.
func (c *certs) caaIssuer(ctx context.Context) (string, error) {
	c.mu.Lock()
	name, directory := c.caaName, ""
	if c.issuer != nil {
		directory = c.issuer.CA
	}
	c.mu.Unlock()
	if name != "" {
		return name, nil
	}
	if directory == "" {
		return "", errors.New("the gateway has not started getting certificates yet")
	}
	var dir struct {
		Meta struct {
			CAAIdentities []string `json:"caaIdentities"`
		} `json:"meta"`
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, directory, nil)
	if err == nil {
		var resp *http.Response
		if resp, err = (&http.Client{Timeout: 30 * time.Second}).Do(req); err == nil {
			defer resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				err = errors.New(resp.Status)
			} else {
				err = json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&dir)
			}
		}
	}
	if err != nil {
		return "", fmt.Errorf("cannot read the CA's CAA name from its ACME directory %s: %w", directory, err)
	}
	if len(dir.Meta.CAAIdentities) == 0 || strings.TrimSpace(dir.Meta.CAAIdentities[0]) == "" {
		return "", fmt.Errorf("the ACME directory %s names no CAA identity, so the gateway cannot check CAA records for it; use a CA whose directory does", directory)
	}
	id := strings.TrimSpace(dir.Meta.CAAIdentities[0])
	c.mu.Lock()
	c.caaName = id
	c.mu.Unlock()
	return id, nil
}
