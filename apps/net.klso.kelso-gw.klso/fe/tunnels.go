package main

import (
	"bytes"
	"cmp"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"log"
	"maps"
	"net"
	"os"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/bouncer/caa"
	"github.com/nepthar/kelso/bouncer/tunnel"
)

// tunnels keeps one tunnel to the relay for each certificate that covers an
// offered name, registering exactly the offered names it covers.
type tunnels struct {
	domain   string
	certs    *certs
	resolver *caa.Resolver
	every    time.Duration // how often certificates are looked at again
	log      *log.Logger
	kicks    chan struct{}
	serve    func(net.Listener) // answers the visitors a tunnel carries
	dropped  func(ruleID string, n uint64)

	mu      sync.Mutex
	relay   relayDoc
	clients map[string]*tunnelClient // by certificate name
	caa     map[string]string        // by name: "ok" or why it is kept home
}

type tunnelClient struct {
	*tunnel.Client
	stop context.CancelFunc
	sent string // the names and rules last given to it, by registered
	leaf []byte // the certificate last announced
}

func registered(names []string, p relayPlan) string {
	return fmt.Sprint(names, p.filters, p.deadlines)
}

// register gives c its names and rules. Filters c refuses are left out: the
// frontend enforces every rule, so they must not take apps offline.
func (t *tunnels) register(c *tunnel.Client, names []string, p relayPlan, now time.Time) error {
	err := c.Set(names, p.timed(now))
	if err == nil {
		return nil
	}
	if bare := c.Set(names, nil); bare != nil {
		return bare
	}
	t.log.Printf("the relay applies no rules for %s: %v", strings.Join(names, ", "), err)
	return nil
}

func newTunnels(domain string, c *certs) *tunnels {
	return &tunnels{
		domain:   domain,
		certs:    c,
		resolver: caa.Public,
		every:    5 * time.Second,
		log:      log.New(os.Stderr, "kelso-gw: relay: ", 0),
		kicks:    make(chan struct{}, 1),
		clients:  map[string]*tunnelClient{},
		caa:      map[string]string{},
	}
}

func (t *tunnels) kick() {
	select {
	case t.kicks <- struct{}{}:
	default:
	}
}

// run follows the routing until ctx ends.
func (t *tunnels) run(ctx context.Context, routing *atomic.Pointer[routing]) {
	tick := time.NewTicker(t.every)
	defer tick.Stop()
	for {
		t.follow(ctx, routing.Load())
		select {
		case <-ctx.Done():
			t.follow(ctx, nil)
			return
		case <-tick.C:
		case <-t.kicks:
		}
	}
}

func (t *tunnels) open() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return len(t.clients) > 0
}

// wanted is the offered names by the certificate that covers them, when a
// relay is set.
func (t *tunnels) wanted(rt *routing) map[string][]string {
	want := map[string][]string{}
	if rt != nil && rt.relay != nil {
		for _, name := range slices.Sorted(maps.Keys(rt.offered)) {
			cert := coveringCert(t.domain, name)
			want[cert] = append(want[cert], name)
		}
	}
	return want
}

func (t *tunnels) relayConfig(relay relayDoc) tunnel.Config {
	cfg := tunnel.Config{Relay: relay.Address, Key: relay.Key}
	if relay.Address == t.domain {
		cfg.Relay = net.JoinHostPort("_bouncer-check."+t.domain, tunnel.DefaultPort)
		cfg.LookupIP = t.resolver.LookupIP
	}
	return cfg
}

func (t *tunnels) follow(ctx context.Context, rt *routing) {
	if ctx.Err() != nil {
		rt = nil
	}
	want := t.wanted(rt)
	now := time.Now()
	var relay relayDoc
	var rules []*rule
	if rt != nil && rt.relay != nil {
		relay, rules = *rt.relay, rt.forRelay(now)
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if relay != t.relay {
		for name := range t.clients {
			t.drop(name)
		}
		t.relay = relay
	}
	maps.DeleteFunc(t.caa, func(name, _ string) bool { return !slices.Contains(want[coveringCert(t.domain, name)], name) })
	for certName, tc := range t.clients {
		if _, ok := t.certs.get(certName); !ok || want[certName] == nil {
			t.drop(certName)
			continue
		}
		p := planRelay(rules, want[certName], now)
		if next := registered(want[certName], p); next != tc.sent {
			if err := t.register(tc.Client, want[certName], p, now); err != nil {
				t.log.Printf("closing the tunnel for %s: %v", certName, err)
				t.drop(certName)
				continue
			}
			tc.sent = next
		}
	}
	for certName, names := range want {
		cert, ok := t.certs.get(certName)
		if !ok {
			continue
		}
		if tc := t.clients[certName]; tc != nil {
			if !bytes.Equal(tc.leaf, cert.Leaf.Raw) {
				tc.leaf = cert.Leaf.Raw
				tc.CertificateChanged()
			}
			continue
		}
		p := planRelay(rules, names, now)
		cfg := t.relayConfig(relay)
		cfg.Certificate = func(context.Context) (*tls.Certificate, error) {
			if c, ok := t.certs.get(certName); ok {
				return &c.Certificate, nil
			}
			return nil, errors.New("the certificate for " + certName + " is not valid now")
		}
		cfg.Names = names
		cfg.CheckCAA = t.checkCAA
		cfg.Dropped = t.dropped
		cfg.Logger = t.log
		client, err := tunnel.New(cfg)
		if err == nil {
			err = t.register(client, names, p, now)
		}
		if err != nil {
			t.log.Printf("cannot open a tunnel for %s: %v", strings.Join(names, ", "), err)
			continue
		}
		cctx, stop := context.WithCancel(ctx)
		t.clients[certName] = &tunnelClient{Client: client, stop: stop, sent: registered(names, p), leaf: cert.Leaf.Raw}
		go client.Run(cctx)
		go t.serve(client)
	}
}

func (t *tunnels) drop(certName string) {
	t.clients[certName].stop()
	delete(t.clients, certName)
}

func (t *tunnels) checkCAA(ctx context.Context, name string) error {
	err := t.caaProblem(ctx, name)
	if errors.Is(ctx.Err(), context.Canceled) {
		return err
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	t.caa[name] = "ok"
	if err != nil {
		t.caa[name] = err.Error()
	}
	return err
}

func (t *tunnels) caaProblem(ctx context.Context, name string) error {
	if t.certs.selfIssued() {
		return nil
	}
	account := t.certs.acmeAccount()
	if account == "" {
		return errors.New("the gateway's ACME account is not known yet, so its CAA record cannot be checked; it is known once a certificate has been issued")
	}
	issuer, err := t.certs.caaIssuer(ctx)
	if err != nil {
		return err
	}
	return caa.Check(ctx, t.resolver, name, issuer, account)
}

type relayStatus struct {
	Address   string            `json:"address"`
	Connected bool              `json:"connected"`
	Since     *time.Time        `json:"since"`
	Error     string            `json:"error"`
	Names     []relayNameStatus `json:"names"`
	// ClosedUntil is set while the relay is flooded and takes no new visitors.
	ClosedUntil *time.Time `json:"closed_until"`
}

// relayNameStatus keeps apart the three facts that must all hold before the
// relay sends visitors for a name.
type relayNameStatus struct {
	Name        string `json:"name"`
	Certificate string `json:"certificate"`
	CAA         string `json:"caa"`
	Relay       string `json:"relay"`
}

func (t *tunnels) status(rt *routing) *relayStatus {
	if rt == nil || rt.relay == nil {
		return nil
	}
	s := &relayStatus{Address: rt.relay.Address, Names: []relayNameStatus{}}
	if len(rt.offered) == 0 {
		s.Error = "no app has its Internet switch on, so the gateway does not connect to the relay"
		return s
	}
	names := slices.Sorted(maps.Keys(rt.offered))
	certNames := map[string]bool{}
	for _, name := range names {
		certNames[coveringCert(t.domain, name)] = true
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	states := map[string]tunnel.NameState{}
	var errs []string
	s.Connected = true
	for _, certName := range slices.Sorted(maps.Keys(certNames)) {
		tc := t.clients[certName]
		if tc == nil {
			s.Connected = false
			if _, ok := t.certs.get(certName); ok {
				errs = append(errs, "connecting with the certificate for "+certName)
			} else {
				errs = append(errs, "waiting for the certificate for "+certName)
			}
			continue
		}
		ts := tc.Status()
		s.Connected = s.Connected && ts.Connected
		if since := ts.ConnectedSince.UTC().Truncate(time.Second); ts.Connected && (s.Since == nil || since.After(*s.Since)) {
			s.Since = &since
		}
		if until := ts.ClosedUntil.UTC(); until.After(time.Now()) && (s.ClosedUntil == nil || until.After(*s.ClosedUntil)) {
			s.ClosedUntil = &until
		}
		if ts.Error != "" && !slices.Contains(errs, ts.Error) {
			errs = append(errs, ts.Error)
		}
		for _, ns := range ts.Names {
			states[ns.Name] = ns
		}
	}
	if !s.Connected {
		s.Since = nil
	}
	s.Error = strings.Join(errs, "; ")
	for _, name := range names {
		checked := t.caa[name]
		ns := relayNameStatus{Name: name, Certificate: "ready", CAA: cmp.Or(checked, "not checked yet"), Relay: "pending"}
		certName := coveringCert(t.domain, name)
		if _, ok := t.certs.get(certName); !ok {
			ns.Certificate = cmp.Or(t.certs.problem(certName), "waiting")
		}
		switch state := states[name]; {
		case ns.Certificate != "ready":
			ns.Relay = "not sent until its certificate is ready"
		case checked != "" && checked != "ok":
			ns.Relay = "not sent until its CAA check passes"
		case state.State == tunnel.Accepted:
			ns.Relay = "accepted"
		case state.State != tunnel.Pending && state.Reason != "":
			ns.Relay = state.Reason
		}
		s.Names = append(s.Names, ns)
	}
	return s
}
