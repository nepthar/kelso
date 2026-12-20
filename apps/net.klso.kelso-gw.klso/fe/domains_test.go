package main

import (
	"testing"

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
	names := []string{"example.com", "*.example.com", "*.other.org"}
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
}
