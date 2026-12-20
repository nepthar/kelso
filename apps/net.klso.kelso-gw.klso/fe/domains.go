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
	Name      string `json:"name"`
	CAA       string `json:"caa"` // "ok", the problem, or "" while not checked
	CAARecord string `json:"caa_record"`
	// Where one of the domain's names points: for the internet, and for this
	// container's own resolver, which may not be the one the household uses.
	WebDNS dnsAnswer `json:"web_dns"`
	LANDNS dnsAnswer `json:"lan_dns"`
}

// domainWatch looks each domain up now and then, for the operator to read.
// Nothing is served or refused by what it finds.
type domainWatch struct {
	tunnels *tunnels
	lan     func(context.Context, string) ([]netip.Addr, error)
	every   time.Duration
	kicks   chan struct{}

	mu    sync.Mutex
	found map[string]domainStatus
}

func newDomainWatch(t *tunnels) *domainWatch {
	return &domainWatch{
		tunnels: t,
		lan: func(ctx context.Context, name string) ([]netip.Addr, error) {
			return net.DefaultResolver.LookupNetIP(ctx, "ip", name)
		},
		every: time.Minute,
		kicks: make(chan struct{}, 1),
		found: map[string]domainStatus{},
	}
}

func (w *domainWatch) kick() {
	select {
	case w.kicks <- struct{}{}:
	default:
	}
}

func (w *domainWatch) run(ctx context.Context, routing *atomic.Pointer[routing]) {
	tick := time.NewTicker(w.every)
	defer tick.Stop()
	for ctx.Err() == nil {
		if rt := routing.Load(); rt != nil {
			w.look(ctx, rt)
		}
		select {
		case <-ctx.Done():
		case <-tick.C:
		case <-w.kicks:
		}
	}
}

func (w *domainWatch) look(ctx context.Context, rt *routing) {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	found := make([]domainStatus, len(rt.domains))
	var wg sync.WaitGroup
	for i, domain := range rt.domains {
		wg.Go(func() { found[i] = w.lookOne(ctx, domain, rt.probe(domain)) })
	}
	wg.Wait()
	w.mu.Lock()
	defer w.mu.Unlock()
	clear(w.found)
	for _, s := range found {
		w.found[s.Name] = s
	}
}

func (w *domainWatch) lookOne(ctx context.Context, domain, probe string) domainStatus {
	s := domainStatus{Name: domain, CAA: "ok"}
	if err := w.tunnels.caaProblem(ctx, domain); err != nil {
		s.CAA = err.Error()
	}
	s.WebDNS = answer(probe, func() ([]netip.Addr, error) { return w.tunnels.resolver.LookupIP(ctx, probe) })
	s.LANDNS = answer(probe, func() ([]netip.Addr, error) { return w.lan(ctx, probe) })
	return s
}

func answer(name string, lookup func() ([]netip.Addr, error)) dnsAnswer {
	a := dnsAnswer{Name: name, Addresses: []string{}}
	ips, err := lookup()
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
