package main

import (
	"cmp"
	"context"
	"errors"
	"log"
	"maps"
	"net"
	"net/netip"
	"os"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/apps/kelso-gw/fe/caa"
	"github.com/nepthar/kelso/bouncer/tunnel"
)

type tunnels struct {
	certs    *certs
	resolver *caa.Resolver
	every    time.Duration
	log      *log.Logger
	kicks    chan struct{}
	serve    func(net.Listener)
	dropped  func(string, uint64)
	gate     relayGate

	current atomic.Pointer[tunnelSnapshot]
}

type tunnelSnapshot struct {
	client    *tunnel.Client
	relay     relayDoc
	names     []publication
	admission admission
}

// admission is the decision sent with every State, and applied here first.
type admission struct {
	Limit int  `json:"limit"`
	Close bool `json:"close"`
}

// With nothing offered to the internet, relayed visitors are closed, never
// merely left without a name.
func admit(rt *routing) admission {
	if len(rt.offered) == 0 {
		return admission{Close: true}
	}
	return admission{Limit: rt.relayLimit}
}

// relayGate applies the admission decision here too: the relay saves work,
// and home never depends on it. It counts a visitor from the tunnel's Accept
// until its connection closes, the TLS handshake included.
type relayGate struct {
	mu    sync.Mutex
	limit int
	open  map[*gatedConn]struct{}
	// Bytes on the tunnel, TLS included: in from visitors, out to them.
	in, out atomic.Uint64
}

func (c *gatedConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	if n > 0 {
		c.gate.in.Add(uint64(n))
	}
	return n, err
}

func (c *gatedConn) Write(p []byte) (int, error) {
	n, err := c.Conn.Write(p)
	if n > 0 {
		c.gate.out.Add(uint64(n))
	}
	return n, err
}

// addresses is how many distinct visitor addresses hold a connection now.
func (g *relayGate) addresses() int {
	g.mu.Lock()
	defer g.mu.Unlock()
	seen := map[netip.Addr]struct{}{}
	for c := range g.open {
		if a := peerAddr(c.RemoteAddr().String()); a.IsValid() {
			seen[a] = struct{}{}
		}
	}
	return len(seen)
}

type gatedConn struct {
	net.Conn
	gate *relayGate
}

func (g *relayGate) set(a admission) {
	g.mu.Lock()
	g.limit = a.Limit
	var end []*gatedConn
	if a.Close {
		g.limit = 0
		end = slices.Collect(maps.Keys(g.open))
	}
	g.mu.Unlock()
	for _, c := range end {
		c.Close()
	}
}

func (g *relayGate) admit(c net.Conn) net.Conn {
	g.mu.Lock()
	if len(g.open) >= g.limit {
		g.mu.Unlock()
		c.Close()
		return nil
	}
	if g.open == nil {
		g.open = map[*gatedConn]struct{}{}
	}
	v := &gatedConn{c, g}
	g.open[v] = struct{}{}
	g.mu.Unlock()
	return v
}

func (c *gatedConn) Close() error {
	c.gate.mu.Lock()
	delete(c.gate.open, c)
	c.gate.mu.Unlock()
	return c.Conn.Close()
}

// gated is a tunnel's visitors, less the ones home does not admit.
type gated struct {
	net.Listener
	gate *relayGate
}

func (l gated) Accept() (net.Conn, error) {
	for {
		c, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		if v := l.gate.admit(c); v != nil {
			return v, nil
		}
	}
}

type publication struct {
	row          relayNameStatus
	send, lookup bool
}

type check struct {
	result  string
	next    time.Time
	running bool
}

type checked struct {
	check  *check
	result string
}

func newTunnels(c *certs) *tunnels {
	return &tunnels{
		certs:    c,
		resolver: caa.Public,
		every:    5 * time.Second,
		log:      log.New(os.Stderr, "kelso-gw: relay: ", 0),
		kicks:    make(chan struct{}, 1),
	}
}

func (t *tunnels) kick() {
	select {
	case t.kicks <- struct{}{}:
	default:
	}
}

func (t *tunnels) relayConfig(relay relayDoc) tunnel.Config {
	cfg := tunnel.Config{Relay: relay.Address, Key: relay.Key}
	// An address with no port is one of the gateway's domains: compile let
	// through nothing else.
	if !strings.Contains(relay.Address, ":") {
		cfg.Relay = net.JoinHostPort("_bouncer-check."+relay.Address, tunnel.DefaultPort)
		cfg.LookupIP = t.resolver.LookupIP
	}
	return cfg
}

func (t *tunnels) open() bool {
	return t.current.Load() != nil
}

func (t *tunnels) run(ctx context.Context, routing *atomic.Pointer[routing]) {
	results := make(chan checked)
	checks := map[string]*check{}
	tick := time.NewTicker(t.every)
	defer tick.Stop()
	var client *tunnel.Client
	var relay relayDoc
	var account string
	var since time.Time
	for ctx.Err() == nil {
		rt := routing.Load()
		var target relayDoc
		if rt != nil && rt.relay != nil {
			target = *rt.relay
		}
		if target != relay {
			if client != nil {
				client.Close()
				client = nil
			}
			// A new relay starts closed, whatever the last one was allowed.
			t.gate.set(admission{Close: true})
			relay = target
			clear(checks)
			if target.Address != "" {
				cfg := t.relayConfig(target)
				cfg.Logger, cfg.Dropped = t.log, t.dropped
				var err error
				client, err = tunnel.Start(ctx, cfg)
				if err != nil {
					t.log.Print(err)
				} else {
					go t.serve(gated{client, &t.gate})
				}
			}
		}
		var rows []publication
		var expiry <-chan time.Time
		var decided admission
		if client != nil {
			if current := t.certs.acmeAccount(); current != account {
				clear(checks)
				account = current
			}
			status := client.Status()
			reconnect := !status.Since.IsZero() && status.Since != since
			since = status.Since
			now := time.Now()
			var ready []string
			rows, ready = t.publications(ctx, rt, checks, results, now, reconnect)
			plan := planRelay(rt.relayRules, ready, now)
			decided = admit(rt)
			state := tunnel.State{Names: ready, Filters: plan.filters, Limit: decided.Limit, Close: decided.Close}
			if err := state.Validate(); err != nil {
				t.log.Print(err)
				decided = admission{Close: true}
				state = tunnel.State{Close: true}
			}
			// Home first: nothing here waits for the relay to act or report.
			t.gate.set(decided)
			client.Set(state)
			if !plan.next.IsZero() {
				expiry = time.After(time.Until(plan.next))
			}
		}
		if client == nil {
			t.current.Store(nil)
		} else {
			t.current.Store(&tunnelSnapshot{client: client, relay: relay, names: rows, admission: decided})
		}
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		case <-expiry:
		case <-t.kicks:
		case done := <-results:
			done.check.record(done.result, time.Now())
		}
	}
}

func (t *tunnels) publications(ctx context.Context, rt *routing, checks map[string]*check, results chan<- checked, now time.Time, reconnect bool) ([]publication, []string) {
	maps.DeleteFunc(checks, func(name string, _ *check) bool { return !rt.offered[name] })
	var rows []publication
	var ready []string
	for _, name := range slices.Sorted(maps.Keys(rt.offered)) {
		c := checks[name]
		if c == nil {
			c = &check{}
			checks[name] = c
		}
		decision := publish(name, t.certProblem(rt, name), *c, now, reconnect)
		if decision.lookup {
			c.running = true
			go t.lookup(ctx, name, c, results)
		}
		rows = append(rows, decision)
		if decision.send {
			ready = append(ready, name)
		}
	}
	return rows, ready
}

func (t *tunnels) certProblem(rt *routing, name string) string {
	cert := coveringCert(rt.domains, name)
	if _, ok := t.certs.get(cert); ok {
		return ""
	}
	return cmp.Or(t.certs.problem(cert), "waiting")
}

func (t *tunnels) lookup(ctx context.Context, name string, c *check, results chan<- checked) {
	result := "ok"
	if err := caaProblem(ctx, t.certs, t.resolver, name); err != nil {
		result = err.Error()
	}
	select {
	case results <- checked{c, result}:
	case <-ctx.Done():
	}
}

func (c *check) record(result string, now time.Time) {
	c.running = false
	c.result = result
	c.next = now.Add(time.Minute)
	if result == "ok" {
		c.next = now.Add(time.Hour)
	}
}

func publish(name, problem string, c check, now time.Time, reconnect bool) publication {
	row := relayNameStatus{Name: name, Certificate: cmp.Or(problem, "ready"), CAA: cmp.Or(c.result, "not checked yet"), Relay: "pending"}
	if problem != "" {
		row.Relay = "not sent until its certificate is ready"
		return publication{row: row}
	}
	passed := c.result == "ok"
	if !passed && c.result != "" {
		row.Relay = "not sent until its CAA check passes"
	}
	due := !now.Before(c.next) || reconnect && !passed
	return publication{row: row, send: passed, lookup: due && !c.running}
}

var errNoAccount = errors.New("the gateway's ACME account is not known yet, so its CAA record cannot be checked; it is known once a certificate has been issued")

// caaProblem is why name's CAA records do not keep its certificates to this
// gateway's ACME account, or nil.
func caaProblem(ctx context.Context, c *certs, r *caa.Resolver, name string) error {
	if c.selfIssued() {
		return nil
	}
	account := c.acmeAccount()
	if account == "" {
		return errNoAccount
	}
	issuer, err := c.caaIssuer(ctx)
	if err != nil {
		return err
	}
	return caa.Check(ctx, r, name, issuer, account)
}

type relayStatus struct {
	Slots     int               `json:"slots"`
	Limit     int               `json:"limit"`     // what the relay reports it applies
	Admission admission         `json:"admission"` // what this frontend asked for
	Version   int               `json:"version"`
	Closed    map[string]uint64 `json:"closed"`
	Dropped   map[string]uint64 `json:"dropped"`
	Active    int               `json:"active"`
	Addresses int               `json:"addresses"` // distinct, with a connection open
	BytesIn   uint64            `json:"bytes_in"`  // from visitors, since this frontend started
	BytesOut  uint64            `json:"bytes_out"` // to visitors
	Address   string            `json:"address"`
	SeenFrom  string            `json:"seen_from"` // this gateway's address, as the relay sees it
	Connected bool              `json:"connected"`
	Since     *time.Time        `json:"since"`
	Error     string            `json:"error"`
	Names     []relayNameStatus `json:"names"`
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
	out := &relayStatus{Address: rt.relay.Address, Admission: admission{Close: true}, Names: []relayNameStatus{}, Closed: map[string]uint64{}, Dropped: map[string]uint64{}}
	current := t.current.Load()
	if current == nil || current.relay != *rt.relay {
		return out
	}
	s := current.client.Status()
	out.Error = s.Error
	out.BytesIn, out.BytesOut = t.gate.in.Load(), t.gate.out.Load()
	out.Version, out.Slots, out.Limit, out.Closed, out.Dropped = s.Version, s.Slots, s.Limit, s.Closed, s.Dropped
	out.Admission = current.admission
	if !s.Since.IsZero() {
		at := s.Since.UTC().Truncate(time.Second)
		out.Since = &at
		out.Connected = true
		out.Active = s.Visitors
		if s.Home.IsValid() {
			out.SeenFrom = s.Home.String()
		}
		out.Addresses = t.gate.addresses()
	}
	for _, p := range current.names {
		row := p.row
		if p.send && out.Connected && slices.Contains(s.Sent, row.Name) {
			row.Relay = "accepted"
		}
		out.Names = append(out.Names, row)
	}
	return out
}
