package main

import (
	"context"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/caddyserver/certmagic"

	"github.com/nepthar/kelso/apps/kelso-gw/fe/testkit"
)

func TestDomainOf(t *testing.T) {
	domains := []string{"example.com", "lab.example.com", "other.org"}
	for host, want := range map[string]string{
		"example.com": "example.com", "a.example.com": "example.com", "lab.example.com": "lab.example.com",
		"a.lab.example.com": "lab.example.com", "notexample.com": "", "": "",
	} {
		if got := domainOf(domains, host); got != want {
			t.Errorf("%q: %q, want %q", host, got, want)
		}
	}
}

// With no domain there is no sign-in host, and a request that names no host
// must not be taken for it.
func TestNoHostWithNoDomain(t *testing.T) {
	h := newHarness(t)
	rev := int64(1)
	h.mustPush(configDoc{Revision: &rev})
	for _, raw := range []string{"GET / HTTP/1.0\r\n\r\n", "GET /forward-auth HTTP/1.1\r\nHost:\r\n\r\n"} {
		resp, _, conn, _ := h.exchange("visitors", nil, raw)
		conn.Close()
		if resp.StatusCode != 404 {
			t.Errorf("%q: %d", raw, resp.StatusCode)
		}
	}
	if rt := h.f.routing.Load(); len(rt.sent) != 0 {
		t.Errorf("bytes counted for no host: %v", rt.sent)
	}
}

// A new token retries what failed with the old one at once.
func TestTokenChangeRetries(t *testing.T) {
	h := newHarness(t, func(f *Frontend) {
		if err := f.certs.start(t.Context(), acmeSettings{selfSigned: true, storage: t.TempDir()}); err != nil {
			t.Fatal(err)
		}
	})
	c := h.f.certs
	names := []string{"*.example.com", "*.other.org"}
	failed := func() {
		c.mu.Lock()
		defer c.mu.Unlock()
		c.errs["*.example.com"], c.errs["*.other.org"] = "the token may not edit this zone", "another failure"
	}
	problems := func() string { return c.problem("*.example.com") + "|" + c.problem("*.other.org") }
	c.manage(names, map[string]string{"example.com": "bad", "other.org": "fine"})
	testkit.Eventually(t, "first certificates", func() bool {
		_, a := c.get("*.example.com")
		_, b := c.get("*.other.org")
		return a && b
	})
	failed()
	c.manage(names, map[string]string{"example.com": "bad", "other.org": "fine"})
	if got := problems(); got != "the token may not edit this zone|another failure" {
		t.Errorf("the same tokens again: %q", got)
	}
	c.manage(names, map[string]string{"example.com": "good", "other.org": "fine"})
	if got := problems(); got != "|another failure" {
		t.Errorf("after example.com's token changed: %q", got)
	}
	// The attempt writes to storage, which the test removes when it returns.
	testkit.Eventually(t, "the new attempt to end", func() bool {
		c.mu.Lock()
		defer c.mu.Unlock()
		return !c.managed["*.example.com"].running
	})
}

// flakyIssuer is a CA that fails for some names, and answers when let.
type flakyIssuer struct {
	*selfIssuer
	mu    sync.Mutex
	fails map[string]bool
	asked map[string]int
	let   chan struct{}
}

func (i *flakyIssuer) Issue(ctx context.Context, req *x509.CertificateRequest) (*certmagic.IssuedCertificate, error) {
	name := req.DNSNames[0]
	i.mu.Lock()
	i.asked[name]++
	fails := i.fails[name]
	i.mu.Unlock()
	<-i.let
	if fails {
		return nil, errors.New("no CAA record")
	}
	return i.selfIssuer.Issue(ctx, req)
}

func (i *flakyIssuer) count(name string) int {
	i.mu.Lock()
	defer i.mu.Unlock()
	return i.asked[name]
}

// A CA allows few failures, so only the operator asks for another try.
func TestFailedCertificateIsRetriedOnlyWhenAsked(t *testing.T) {
	const good, bad, expired, renewing = "*.good.example.com", "*.example.com", "*.old.example.com", "*.soon.example.com"
	// Under a domain of its own, whose CAA record a retry for example.com did not check.
	const nested = "*.lab.example.com"
	storage := t.TempDir()
	self, err := newSelfIssuer()
	if err != nil {
		t.Fatal(err)
	}
	ca := &flakyIssuer{selfIssuer: self, fails: map[string]bool{bad: true, expired: true, renewing: true, nested: true}, asked: map[string]int{}, let: make(chan struct{})}
	pki := testkit.New(t)
	soon := time.Now().Add(10 * time.Minute)
	for name, until := range map[string]time.Time{expired: time.Now().Add(-time.Minute), renewing: soon} {
		pair := pki.IssueUntil(t, until, name)
		key, err := x509.MarshalPKCS8PrivateKey(pair.PrivateKey)
		if err != nil {
			t.Fatal(err)
		}
		for path, data := range map[string][]byte{
			certmagic.StorageKeys.SiteCert(ca.IssuerKey(), name):       pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: pair.Certificate[0]}),
			certmagic.StorageKeys.SitePrivateKey(ca.IssuerKey(), name): pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: key}),
			certmagic.StorageKeys.SiteMeta(ca.IssuerKey(), name):       []byte(`{"sans": ["` + name + `"]}`),
		} {
			if err := (&certmagic.FileStorage{Path: storage}).Store(t.Context(), path, data); err != nil {
				t.Fatal(err)
			}
		}
	}
	h := newHarness(t, func(f *Frontend) {
		if err := f.certs.start(t.Context(), acmeSettings{selfSigned: true, storage: storage}); err != nil {
			t.Fatal(err)
		}
		f.certs.magic.Issuers = []certmagic.Issuer{ca}
	})
	c := h.f.certs
	press := func() {
		t.Helper()
		if code, _ := h.controlCall("POST", "/certificates/retry", `{"domain": "example.com"}`); code != 200 {
			t.Fatalf("retry: %d", code)
		}
	}
	// certmagic holds a name's lock for as long as it means to go on trying.
	settled := func() bool {
		locks, err := os.ReadDir(filepath.Join(storage, "locks"))
		c.mu.Lock()
		defer c.mu.Unlock()
		for _, a := range c.managed {
			if a.running {
				return false
			}
		}
		return err == nil && len(locks) == 0
	}
	asked := func(when string, want ...int) {
		t.Helper()
		for i, name := range []string{good, bad, expired, renewing, nested} {
			testkit.Eventually(t, when+": "+name, func() bool { return ca.count(name) >= want[i] })
			if got := ca.count(name); got != want[i] {
				t.Errorf("%s: %s was asked for %d times, want %d", when, name, got, want[i])
			}
		}
	}

	c.manage([]string{good, bad, expired, renewing, nested}, map[string]string{"example.com": "token", "lab.example.com": "token"})
	asked("at first", 1, 1, 1, 1, 1)
	press()
	asked("pressed while each is tried", 1, 1, 1, 1, 1)
	close(ca.let)
	testkit.Eventually(t, "an end to trying", settled)
	asked("after failing", 1, 1, 1, 1, 1)
	for name, want := range map[string]struct {
		ready bool
		err   string
	}{
		good:     {true, ""},
		bad:      {false, "no CAA record"},
		expired:  {false, "no CAA record"},
		renewing: {true, "no CAA record"},
		nested:   {false, "no CAA record"},
	} {
		if _, ready := c.get(name); ready != want.ready || c.problem(name) != want.err {
			t.Errorf("%s: ready %v, %q", name, ready, c.problem(name))
		}
	}

	ca.mu.Lock()
	clear(ca.fails)
	ca.mu.Unlock()
	press()
	testkit.Eventually(t, "every certificate", func() bool {
		_, a := c.get(bad)
		_, b := c.get(expired)
		r, ok := c.get(renewing)
		return a && b && ok && r.Leaf.NotAfter.After(soon) && settled()
	})
	asked("after the cause is fixed", 1, 2, 2, 2, 1)
	press()
	testkit.Eventually(t, "nothing to try", settled)
	asked("with all ready", 1, 2, 2, 2, 1)
	if _, ready := c.get(nested); ready {
		t.Error("a retry for example.com got lab.example.com's certificate")
	}
}

// A CAA record has to name the account before the first certificate is ordered.
func TestAccountIsRegisteredAtStart(t *testing.T) {
	var ca *httptest.Server
	var accounts, orders atomic.Int64
	ca = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Replay-Nonce", "nonce")
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/order":
			orders.Add(1)
			http.Error(w, "no orders here", http.StatusInternalServerError)
		case "/directory":
			fmt.Fprintf(w, `{"newNonce": "%[1]s/nonce", "newAccount": "%[1]s/account", "newOrder": "%[1]s/order", "revokeCert": "%[1]s/revoke", "keyChange": "%[1]s/key"}`, ca.URL)
		case "/account":
			accounts.Add(1)
			w.Header().Set("Location", ca.URL+"/acct/9")
			w.WriteHeader(http.StatusCreated)
			io.WriteString(w, `{"status": "valid"}`)
		}
	}))
	defer ca.Close()
	storage := t.TempDir()
	h := newHarness(t, func(f *Frontend) {
		f.certs.start(t.Context(), acmeSettings{email: "Ops@example.com", ca: ca.URL + "/directory", storage: storage})
	})
	testkit.Eventually(t, "an account with no domain added", func() bool {
		_, status := h.controlCall("GET", "/status", nil)
		return status["acme_account"] == ca.URL+"/acct/9" && status["acme_problem"] == ""
	})
	// Where certmagic looks for the account it orders with.
	for _, file := range []string{"ops.json", "ops.key"} {
		if found, _ := filepath.Glob(filepath.Join(storage, "acme", "*", "users", "ops@example.com", file)); len(found) != 1 {
			t.Errorf("%s is not in certmagic's storage", file)
		}
	}
	// certmagic orders with that account, and asks the CA for no other.
	h.mustPush(h.baseline())
	testkit.Eventually(t, "an order", func() bool { return orders.Load() > 0 })
	if got := accounts.Load(); got != 1 {
		t.Errorf("the CA was asked for an account %d times, want once", got)
	}
}
