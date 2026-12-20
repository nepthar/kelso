package main

import (
	"cmp"
	"context"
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

	"github.com/nepthar/kelso/bouncer/tunnel"
)

type tunnels struct {
	certs  *certs
	lookup func(context.Context, string) ([]netip.Addr, error)
	every  time.Duration
	log    *log.Logger
	kicks  chan struct{}
	serve  func(net.Listener)
	report func(tunnel.Report)
	gate   relayGate

	current atomic.Pointer[tunnelSnapshot]
}

func (f *Frontend) relayReport(report tunnel.Report) {
	for id, n := range report.Dropped {
		f.relayDropped(id, n)
	}
	for _, r := range report.Refusals {
		if !r.IP.IsValid() || r.Reason == "" {
			continue
		}
		f.recent.add(&entry{
			Time: r.Time, Client: r.IP.String(), Origin: "internet", Via: "relay",
			Host: r.Name, Refusal: r.Reason, Rule: r.Rule,
		})
	}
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

// With no name for the relay to carry, relayed visitors are closed, never
// merely left without a name.
func admit(rt *routing) admission {
	if len(rt.relayNames) == 0 {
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
	row  relayNameStatus
	send bool
}

// The relay is found through public resolvers: on a split-DNS LAN the home's
// own would answer with the gateway itself.
var publicDNS = []string{"1.1.1.1:53", "8.8.8.8:53", "9.9.9.9:53"}

func publicLookup() func(context.Context, string) ([]netip.Addr, error) {
	var turn atomic.Uint32
	r := &net.Resolver{PreferGo: true, Dial: func(ctx context.Context, network, _ string) (net.Conn, error) {
		// Each try asks the next server.
		server := publicDNS[int(turn.Add(1))%len(publicDNS)]
		return (&net.Dialer{}).DialContext(ctx, network, server)
	}}
	return func(ctx context.Context, host string) ([]netip.Addr, error) {
		return r.LookupNetIP(ctx, "ip", host+".")
	}
}

func newTunnels(c *certs) *tunnels {
	return &tunnels{
		certs:  c,
		lookup: publicLookup(),
		every:  5 * time.Second,
		log:    log.New(os.Stderr, "kelso-gw: relay: ", 0),
		kicks:  make(chan struct{}, 1),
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
		cfg.LookupIP = t.lookup
	}
	return cfg
}

func (t *tunnels) open() bool {
	return t.current.Load() != nil
}

func (t *tunnels) run(ctx context.Context, routing *atomic.Pointer[routing]) {
	tick := time.NewTicker(t.every)
	defer tick.Stop()
	var client *tunnel.Client
	var relay relayDoc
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
			if target.Address != "" {
				cfg := t.relayConfig(target)
				cfg.Logger, cfg.OnReport = t.log, t.report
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
			var ready []string
			rows, ready = t.publications(rt)
			plan := planRelay(rt.relayRules, ready, time.Now())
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
		}
	}
}

// publications is each name the controller lets the relay carry. One is
// sent once its certificate can answer for it.
func (t *tunnels) publications(rt *routing) ([]publication, []string) {
	var rows []publication
	var ready []string
	for _, name := range rt.relayNames {
		row := relayNameStatus{Name: name, Certificate: "ready", Relay: "pending"}
		problem := t.certProblem(rt, name)
		if problem != "" {
			row.Certificate, row.Relay = problem, "not sent until its certificate is ready"
		} else {
			ready = append(ready, name)
		}
		rows = append(rows, publication{row, problem == ""})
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

// relayNameStatus keeps apart the two facts that must both hold before the
// relay sends visitors for a name.
type relayNameStatus struct {
	Name        string `json:"name"`
	Certificate string `json:"certificate"`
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
