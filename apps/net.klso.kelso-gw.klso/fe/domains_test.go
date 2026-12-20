package main

import (
	"context"
	"errors"
	"fmt"
	"net/netip"
	"slices"
	"testing"
	"time"

	"github.com/nepthar/kelso/apps/kelso-gw/fe/caa"
	"github.com/nepthar/kelso/apps/kelso-gw/fe/testkit"
	"github.com/nepthar/kelso/bouncer/tunnel"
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

// The watch looks a domain up when what it asks changes, not on every config.
func TestDomainWatch(t *testing.T) {
	h := newHarness(t)
	domains := func() map[string]map[string]any {
		_, status := h.controlCall("GET", "/status", nil)
		out := map[string]map[string]any{}
		for _, d := range status["domains"].([]any) {
			out[d.(map[string]any)["name"].(string)] = d.(map[string]any)
		}
		return out
	}
	looked := func(name string) bool {
		d := domains()[name]
		return d != nil && fmt.Sprint(d["web_dns"].(map[string]any)["addresses"]) == "[192.0.2.7]" &&
			fmt.Sprint(d["lan_dns"].(map[string]any)["addresses"]) == "[10.0.0.7]"
	}
	doc := h.baseline()
	h.mustPush(doc)
	testkit.Eventually(t, "first lookup", func() bool { return looked("example.com") })
	if d := domains()["example.com"]; d["caa"] != "" || d["web_dns"].(map[string]any)["name"] != "home.example.com" {
		t.Errorf("with no relay the CAA record is not checked, and the sign-in host is the name looked up: %v", d)
	}
	before := h.lookups.Load()

	doc.Hosts[1].Paused = true
	h.mustPush(doc)
	doc.Hosts[1].Paused = false
	h.mustPush(doc)
	time.Sleep(50 * time.Millisecond)
	if got := h.lookups.Load(); got != before {
		t.Errorf("a config that asks nothing new looked up %d more times", got-before)
	}

	doc.Domains = append(doc.Domains, domainDoc{Name: "other.org", DNSToken: "other-token"})
	h.mustPush(doc)
	testkit.Eventually(t, "lookup for the new domain", func() bool { return looked("other.org") })
	if name := domains()["other.org"]["web_dns"].(map[string]any)["name"]; name != dnsProbe+".other.org" {
		t.Errorf("a domain with no name is looked up by %v", name)
	}

	key := "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
	if err := tunnel.CheckKey(key); err != nil {
		t.Fatal(err)
	}
	doc.Relay = &relayConfig{relayDoc: relayDoc{Address: "127.0.0.1:1", Key: key}}
	h.mustPush(doc)
	testkit.Eventually(t, "CAA check once a relay needs it", func() bool { return domains()["other.org"]["caa"] == "ok" })
}

func TestDomainLookups(t *testing.T) {
	slow := func(ctx context.Context, _ string) ([]netip.Addr, error) {
		<-ctx.Done()
		return nil, ctx.Err()
	}
	w := newDomainWatch(nil)
	w.caa = func(ctx context.Context, _ string) error { _, err := slow(ctx, ""); return err }
	w.web = slow
	w.lan = func(context.Context, string) ([]netip.Addr, error) {
		return []netip.Addr{netip.MustParseAddr("::ffff:10.0.0.7"), netip.MustParseAddr("10.0.0.7")}, nil
	}

	// With the internet down, the home's own resolver still gets its answer.
	ctx, cancel := context.WithTimeout(t.Context(), 100*time.Millisecond)
	defer cancel()
	s := w.lookOne(ctx, question{"example.com", "a.example.com", true})
	if !slices.Equal(s.LANDNS.Addresses, []string{"10.0.0.7"}) || s.LANDNS.Error != "" {
		t.Errorf("LAN DNS behind slow public lookups: %+v", s.LANDNS)
	}
	if s.WebDNS.Error == "" || s.CAA != "unknown" || s.settled() {
		t.Errorf("slow public lookups: %+v", s)
	}

	// A lookup cut short by stopping does not replace what was found.
	w.found = map[string]domainStatus{"example.com": {Name: "example.com", CAA: "ok"}}
	stopped, stop := context.WithCancel(t.Context())
	stop()
	if w.look(stopped, []question{{"example.com", "a.example.com", true}}) || w.found["example.com"].CAA != "ok" {
		t.Errorf("after a stopped lookup: %+v", w.found)
	}

	for state, err := range map[string]error{
		"ok":      nil,
		"unknown": errNoAccount,
		"wrong":   errors.New("example.com has no CAA record"),
	} {
		w.caa = func(context.Context, string) error { return err }
		if got, _ := w.checkCAA(t.Context(), "example.com"); got != state {
			t.Errorf("%v: %q, want %q", err, got, state)
		}
	}
	silent := &caa.Resolver{Servers: []string{"127.0.0.1:1"}, Timeout: 50 * time.Millisecond}
	w.caa = func(ctx context.Context, name string) error {
		return caa.Check(ctx, silent, name, "letsencrypt.org", "acct")
	}
	if got, _ := w.checkCAA(t.Context(), "example.com"); got != "unknown" {
		t.Errorf("a CAA answer that never came: %q", got)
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
