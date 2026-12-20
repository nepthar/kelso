package main

import (
	"context"
	"errors"
	"net"
	"net/netip"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/apps/kelso-gw/fe/caa"
)

// domainOf is the one of domains that host is or is under, the longest when
// one domain is under another; "" when none.
func domainOf(domains []string, host string) string {
	best := ""
	for _, d := range domains {
		if (host == d || strings.HasSuffix(host, "."+d)) && len(d) > len(best) {
			best = d
		}
	}
	return best
}

// coveringCert is the name of the certificate the frontend keeps for host:
// a domain's own, or the wildcard one label up.
func coveringCert(domains []string, host string) string {
	if slices.Contains(domains, host) {
		return host
	}
	_, parent, _ := strings.Cut(host, ".")
	return "*." + parent
}

// dnsProbe is looked up under a domain that serves no name yet. Only a
// wildcard record answers for it.
const dnsProbe = "kelso-gw-check"

type dnsAnswer struct {
	Name      string   `json:"name"`
	Addresses []string `json:"addresses"`
	Error     string   `json:"error"`
}

type domainStatus struct {
	Name string `json:"name"`
	// "ok"; "wrong", with the record to change; "unknown" when it could not
	// be read; "" when not checked, as with no relay to need it.
	CAA        string `json:"caa"`
	CAAProblem string `json:"caa_problem"`
	CAARecord  string `json:"caa_record"`
	// Where one of the domain's names points: for the internet, and for this
	// container's own resolver, which may not be the one the household uses.
	WebDNS dnsAnswer `json:"web_dns"`
	LANDNS dnsAnswer `json:"lan_dns"`
}

func (s domainStatus) settled() bool {
	return (s.CAA == "" || s.CAA == "ok") && s.WebDNS.Error == "" && s.LANDNS.Error == ""
}

// question is what is looked up for one domain.
type question struct {
	domain, probe string
	caa           bool // only a relay needs the record
}

func (rt *routing) questions() []question {
	if rt == nil {
		return nil
	}
	var qs []question
	for _, d := range rt.domains {
		qs = append(qs, question{d, rt.probe(d), rt.relay != nil})
	}
	return qs
}

type lookupIP func(context.Context, string) ([]netip.Addr, error)

// domainWatch looks each domain up for the operator to read. Nothing is
// served or refused by what it finds.
type domainWatch struct {
	caa      func(ctx context.Context, domain string) error
	web, lan lookupIP
	kicks    chan struct{}

	mu    sync.Mutex
	found map[string]domainStatus
}

const (
	// Public DNS gets longer than the home's own resolver, which answers
	// at once when it is there at all.
	webTimeout, lanTimeout = 10 * time.Second, 3 * time.Second
	domainsUnsettled       = time.Minute
	domainsSettled         = time.Hour
)

func newDomainWatch(c *certs) *domainWatch {
	return &domainWatch{
		caa: func(ctx context.Context, domain string) error { return caaProblem(ctx, c, caa.Public, domain) },
		web: caa.Public.Addresses,
		lan: func(ctx context.Context, name string) ([]netip.Addr, error) {
			return net.DefaultResolver.LookupNetIP(ctx, "ip", name)
		},
		kicks: make(chan struct{}, 1),
		found: map[string]domainStatus{},
	}
}

// kick says the config changed. Only a change in what is asked looks again.
func (w *domainWatch) kick() {
	select {
	case w.kicks <- struct{}{}:
	default:
	}
}

func (w *domainWatch) run(ctx context.Context, routing *atomic.Pointer[routing]) {
	var asked []question
	next := time.NewTimer(0)
	defer next.Stop()
	for {
		due := false
		select {
		case <-ctx.Done():
			return
		case <-next.C:
			due = true
		case <-w.kicks:
		}
		qs := routing.Load().questions()
		if !due && slices.Equal(qs, asked) {
			continue
		}
		asked = qs
		wait := domainsSettled
		if !w.look(ctx, qs) {
			wait = domainsUnsettled
		}
		next.Reset(wait)
	}
}

// look reports whether every answer came and no record needs a change.
func (w *domainWatch) look(ctx context.Context, qs []question) bool {
	found := make([]domainStatus, len(qs))
	var wg sync.WaitGroup
	for i, q := range qs {
		wg.Go(func() { found[i] = w.lookOne(ctx, q) })
	}
	wg.Wait()
	// Stopping ends every lookup with an error that says nothing of DNS.
	if ctx.Err() != nil {
		return false
	}
	settled := true
	byName := make(map[string]domainStatus, len(found))
	for _, s := range found {
		byName[s.Name] = s
		settled = settled && s.settled()
	}
	w.mu.Lock()
	w.found = byName
	w.mu.Unlock()
	return settled
}

// lookOne asks all three at once, each with its own time: with the internet
// down the public lookups must not use up the LAN's.
func (w *domainWatch) lookOne(ctx context.Context, q question) domainStatus {
	s := domainStatus{Name: q.domain}
	var wg sync.WaitGroup
	if q.caa {
		wg.Go(func() { s.CAA, s.CAAProblem = w.checkCAA(ctx, q.domain) })
	}
	wg.Go(func() { s.WebDNS = answer(ctx, webTimeout, q.probe, w.web) })
	wg.Go(func() { s.LANDNS = answer(ctx, lanTimeout, q.probe, w.lan) })
	wg.Wait()
	return s
}

func (w *domainWatch) checkCAA(ctx context.Context, domain string) (state, problem string) {
	ctx, cancel := context.WithTimeout(ctx, webTimeout)
	defer cancel()
	switch err := w.caa(ctx, domain); {
	case err == nil:
		return "ok", ""
	case errors.Is(err, errNoAccount) || caa.Unknown(err) || ctx.Err() != nil:
		return "unknown", err.Error()
	default:
		return "wrong", err.Error()
	}
}

func answer(ctx context.Context, timeout time.Duration, name string, lookup lookupIP) dnsAnswer {
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	a := dnsAnswer{Name: name, Addresses: []string{}}
	ips, err := lookup(ctx, name)
	var none *net.DNSError
	if err != nil && !(errors.As(err, &none) && none.IsNotFound) {
		a.Error = err.Error()
	}
	for _, ip := range ips {
		a.Addresses = append(a.Addresses, ip.Unmap().String())
	}
	slices.Sort(a.Addresses)
	a.Addresses = slices.Compact(a.Addresses)
	return a
}

// probe is the name looked up to see where domain's names point: one it
// serves, or else one only a wildcard record answers for.
func (rt *routing) probe(domain string) string {
	if domainOf(rt.domains, rt.authHost) == domain {
		return rt.authHost
	}
	hosts := []string{}
	for h := range rt.hosts {
		if domainOf(rt.domains, h) == domain {
			hosts = append(hosts, h)
		}
	}
	if len(hosts) > 0 {
		return slices.Min(hosts)
	}
	return dnsProbe + "." + domain
}

// status is every domain in rt, with what was found for it last.
func (w *domainWatch) status(rt *routing, account, issuer string) []domainStatus {
	out := []domainStatus{}
	if rt == nil {
		return out
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	for _, domain := range rt.domains {
		s, ok := w.found[domain]
		if !ok {
			s = domainStatus{Name: domain, WebDNS: dnsAnswer{Addresses: []string{}}, LANDNS: dnsAnswer{Addresses: []string{}}}
		}
		if account != "" && issuer != "" {
			s.CAARecord = caa.Record(domain, issuer, account)
		}
		out = append(out, s)
	}
	return out
}
