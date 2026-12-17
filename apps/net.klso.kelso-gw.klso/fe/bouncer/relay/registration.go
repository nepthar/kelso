package relay

import (
	"context"
	"crypto/hmac"
	"errors"
	"fmt"
	"io"
	"maps"
	"net"
	"net/netip"
	"os"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/bouncer/caa"
	"github.com/nepthar/kelso/bouncer/sni"
	"github.com/nepthar/kelso/bouncer/tunnel"
	"github.com/quic-go/quic-go"
)

// A registration is one home's tunnel: the names and filters it last sent.
type registration struct {
	seq       uint64
	certKey   string // the home certificate's public key; empty without one
	conn      *quic.Conn
	remote    string
	certNames []string
	control   *quic.Stream
	writeMu   sync.Mutex
	notify    chan struct{}
	applied   atomic.Pointer[applied]

	connections, bytesIn, bytesOut atomic.Uint64
	active                         atomic.Int64
}

type applied struct {
	revision uint64
	order    []string // names as sent
	names    []string // names that passed the checks
	refused  map[string]string
	filters  []*filter
}

type filter struct {
	id       string
	prefixes []netip.Prefix
	names    []string
	deadline time.Time
	dropped  *atomic.Uint64
}

// match returns the first live filter that drops addr visiting host.
func (a *applied) match(addr netip.Addr, host string, now time.Time) *filter {
	for _, f := range a.filters {
		if !f.deadline.IsZero() && !now.Before(f.deadline) {
			continue
		}
		if len(f.prefixes) > 0 && !slices.ContainsFunc(f.prefixes, func(p netip.Prefix) bool { return p.Contains(addr) }) {
			continue
		}
		if len(f.names) > 0 && !slices.ContainsFunc(f.names, func(n string) bool { return sni.Matches(n, host) }) {
			continue
		}
		return f
	}
	return nil
}

func (r *Relay) acceptTunnels(ctx context.Context) {
	for {
		conn, err := r.quic.Accept(ctx)
		if err != nil {
			if ctx.Err() != nil || errors.Is(err, quic.ErrServerClosed) {
				return
			}
			r.log.Printf("QUIC accept: %v", err)
			continue
		}
		from := visitorKey(conn.RemoteAddr().(*net.UDPAddr).AddrPort().Addr())
		if !r.admitUnproven(from) {
			r.verbosef("refusing a tunnel from %s: too many connections are waiting to prove the key", conn.RemoteAddr())
			_ = conn.CloseWithError(1, "the relay is busy; try again later")
			continue
		}
		r.spawn(func() { r.handleTunnel(ctx, conn, from) })
	}
}

func (r *Relay) admitUnproven(from netip.Prefix) bool {
	r.unprovenMu.Lock()
	defer r.unprovenMu.Unlock()
	total := 0
	for _, n := range r.unproven {
		total += n
	}
	if total >= maxUnproven || r.unproven[from] >= maxUnprovenPerAddr {
		return false
	}
	r.unproven[from]++
	return true
}

func (r *Relay) proven(from netip.Prefix) {
	r.unprovenMu.Lock()
	defer r.unprovenMu.Unlock()
	if r.unproven[from]--; r.unproven[from] == 0 {
		delete(r.unproven, from)
	}
}

// authenticate checks the home's key proof and only then answers with the
// relay's. It returns the control stream, on which nothing has been read
// past the proof.
func (r *Relay) authenticate(ctx context.Context, conn *quic.Conn) (*quic.Stream, error) {
	deadline := time.Now().Add(authWait)
	actx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	control, err := conn.AcceptStream(actx)
	if err != nil {
		return nil, fmt.Errorf("no key proof within %s", authWait)
	}
	_ = control.SetDeadline(deadline)
	defer func() { _ = control.SetDeadline(time.Time{}) }()
	got := make([]byte, tunnel.ProofSize)
	if _, err := io.ReadFull(control, got); err != nil {
		if errors.Is(err, os.ErrDeadlineExceeded) {
			return nil, fmt.Errorf("no key proof within %s", authWait)
		}
		return nil, fmt.Errorf("no key proof: %w", err)
	}
	state := conn.ConnectionState().TLS
	want, err := tunnel.Proof(r.cfg.Key, tunnel.HomeSide, state)
	if err != nil {
		return nil, err
	}
	if !hmac.Equal(got, want) {
		_ = conn.CloseWithError(tunnel.KeyRefused, "key refused")
		return nil, errors.New("the key did not match")
	}
	answer, err := tunnel.Proof(r.cfg.Key, tunnel.RelaySide, state)
	if err != nil {
		return nil, err
	}
	if _, err := control.Write(answer); err != nil {
		return nil, fmt.Errorf("could not answer the key proof: %w", err)
	}
	return control, nil
}

func (r *Relay) handleTunnel(ctx context.Context, conn *quic.Conn, from netip.Prefix) {
	remote := conn.RemoteAddr().String()
	control, err := r.authenticate(ctx, conn)
	r.proven(from)
	if err != nil {
		r.log.Printf("refused a tunnel from %s: %v", remote, err)
		_ = conn.CloseWithError(1, err.Error()) // no-op if already closed with KeyRefused
		return
	}
	reg := &registration{
		conn:    conn,
		remote:  remote,
		control: control,
		notify:  make(chan struct{}, 1),
	}
	var expiry time.Time
	if r.checksNames() {
		var raw [][]byte
		for _, c := range conn.ConnectionState().TLS.PeerCertificates {
			raw = append(raw, c.Raw)
		}
		if reg.certNames, expiry, err = verifyHomeCert(raw, r.cfg.Roots, r.cfg.AllowSuffixes); err != nil {
			r.log.Printf("refused a tunnel from %s: certificate refused: %v", remote, err)
			_ = conn.CloseWithError(1, "certificate refused: "+err.Error())
			return
		}
		reg.certKey = string(conn.ConnectionState().TLS.PeerCertificates[0].RawSubjectPublicKeyInfo)
	}

	r.mu.Lock()
	sameKey := 0
	for o := range r.regs {
		if reg.certKey != "" && o.certKey == reg.certKey {
			sameKey++
		}
	}
	switch {
	case len(r.regs) >= r.cfg.MaxTunnels:
		r.mu.Unlock()
		r.log.Printf("refusing a tunnel from %s: -max-tunnels reached", reg.remote)
		_ = conn.CloseWithError(1, "the relay has no room for another tunnel")
		return
	case sameKey >= maxTunnelsPerKey:
		r.mu.Unlock()
		r.log.Printf("refusing a tunnel from %s: %d tunnels already use its certificate's key", reg.remote, sameKey)
		_ = conn.CloseWithError(1, fmt.Sprintf("%d tunnels already use this certificate's key; close one first", sameKey))
		return
	}
	r.seq++
	reg.seq = r.seq
	r.regs[reg] = true
	r.mu.Unlock()
	defer r.unregister(reg)

	if r.checksNames() {
		r.log.Printf("home %s connected with a certificate for %s", reg.remote, strings.Join(reg.certNames, ", "))
	} else {
		r.log.Printf("home %s connected", reg.remote)
	}
	defer func() { r.log.Printf("home %s disconnected", reg.remote) }()

	go func() {
		var expired <-chan time.Time
		if !expiry.IsZero() {
			timer := time.NewTimer(time.Until(expiry))
			defer timer.Stop()
			expired = timer.C
		}
		select {
		case <-conn.Context().Done():
		case <-ctx.Done():
			_ = conn.CloseWithError(0, "relay shutting down")
		case <-expired:
			r.log.Printf("home %s: certificate expired", reg.remote)
			_ = conn.CloseWithError(1, "certificate expired")
		}
	}()

	go r.writeLoop(reg)

	// A tunnel holds a -max-tunnels slot, so it must serve a name soon.
	_ = reg.control.SetReadDeadline(time.Now().Add(firstMessageWait))
	serving := false
	tokens := 20.0
	lastRefill := time.Now()
	msgs := tunnel.NewMessageReader(reg.control)
	for {
		var msg tunnel.Registration
		err := msgs.Read(&msg)
		var bad *tunnel.MalformedError
		switch {
		case !serving && errors.Is(err, os.ErrDeadlineExceeded):
			_ = conn.CloseWithError(1, fmt.Sprintf("no name was accepted within %s", firstMessageWait))
			return
		case errors.As(err, &bad):
			r.send(reg, tunnel.Reply{Type: tunnel.ReplyRefused, Error: err.Error()})
			continue
		case errors.Is(err, io.EOF):
			_ = conn.CloseWithError(0, "control stream closed")
			return
		case err != nil:
			_ = conn.CloseWithError(1, err.Error())
			return
		}
		now := time.Now()
		tokens = min(20.0, tokens+now.Sub(lastRefill).Seconds()*2.0)
		lastRefill = now
		if tokens < 1.0 {
			wait := time.Duration((1.0 - tokens) / 2.0 * float64(time.Second))
			select {
			case <-time.After(wait):
				tokens = 0
				lastRefill = time.Now()
			case <-conn.Context().Done():
				return
			}
		} else {
			tokens--
		}
		if err := r.apply(conn.Context(), reg, msg); err != nil {
			r.log.Printf("home %s: refused revision %d: %v", reg.remote, msg.Revision, err)
			r.send(reg, tunnel.Reply{Type: tunnel.ReplyRefused, Revision: msg.Revision, Error: err.Error()})
		}
		if a := reg.applied.Load(); !serving && a != nil && len(a.names) > 0 {
			serving = true
			_ = reg.control.SetReadDeadline(time.Time{})
		}
	}
}

func (r *Relay) send(reg *registration, rep tunnel.Reply) {
	reg.writeMu.Lock()
	defer reg.writeMu.Unlock()
	_ = reg.control.SetWriteDeadline(time.Now().Add(10 * time.Second))
	if err := tunnel.WriteMessage(reg.control, rep); err != nil {
		r.log.Printf("home %s: control stream write failed: %v", reg.remote, err)
		_ = reg.conn.CloseWithError(1, "control stream write failed")
	}
}

func (r *Relay) apply(ctx context.Context, reg *registration, msg tunnel.Registration) error {
	if err := msg.Validate(); err != nil {
		return err
	}
	prev := reg.applied.Load()
	if prev != nil && msg.Revision <= prev.revision {
		return fmt.Errorf("revision %d is not newer than %d", msg.Revision, prev.revision)
	}

	counts := map[string]*atomic.Uint64{}
	if prev != nil {
		for _, f := range prev.filters {
			counts[f.id] = f.dropped
		}
	}
	var filters []*filter
	now := time.Now()
	for _, f := range msg.Filters {
		nf := &filter{id: f.ID, names: f.Names, dropped: counts[f.ID]}
		if nf.dropped == nil {
			nf.dropped = new(atomic.Uint64)
		}
		for _, p := range f.CIDRs {
			nf.prefixes = append(nf.prefixes, p.Masked())
		}
		if f.ExpiresIn > 0 {
			nf.deadline = now.Add(time.Duration(f.ExpiresIn) * time.Second)
		}
		filters = append(filters, nf)
	}
	// Filters only drop visitors, so they apply while new names are checked.
	if prev != nil {
		early := *prev
		early.filters = filters
		reg.applied.Store(&early)
	}

	// A name already served keeps its result: rechecking it on every message
	// would delay filters and drop it on a passing DNS failure.
	var fresh []string
	if prev != nil {
		fresh = slices.DeleteFunc(slices.Clone(msg.Names), func(n string) bool { return slices.Contains(prev.names, n) })
	} else {
		fresh = msg.Names
	}
	refused := r.checkNames(ctx, reg, fresh)
	next := &applied{revision: msg.Revision, order: msg.Names, refused: refused, filters: filters}
	for _, n := range msg.Names {
		if _, bad := refused[n]; !bad {
			next.names = append(next.names, n)
		}
	}

	var oldNames []string
	if prev != nil {
		oldNames = prev.names
	}
	r.mu.Lock()
	touched := map[*registration]bool{reg: true}
	before := map[string]*registration{}
	for _, n := range next.names {
		before[n] = r.owner(n)
	}
	for _, n := range oldNames {
		r.claims[n] = slices.DeleteFunc(r.claims[n], func(o *registration) bool { return o == reg })
		if len(r.claims[n]) == 0 {
			delete(r.claims, n)
		}
	}
	for _, n := range slices.Concat(oldNames, next.names) {
		for _, o := range r.claims[n] {
			touched[o] = true
		}
	}
	for _, n := range next.names {
		r.claims[n] = append(r.claims[n], reg)
	}
	reg.applied.Store(next)
	for _, n := range next.names {
		if old := before[n]; old != nil && old != reg && r.owner(n) == reg {
			r.log.Printf("%s moved from home %s to the newer home %s", n, old.remote, reg.remote)
		}
	}
	r.mu.Unlock()

	// A home sends refused names again every minute; log only what changed.
	if prev == nil || !slices.Equal(next.names, prev.names) || !slices.EqualFunc(next.filters, prev.filters, func(a, b *filter) bool { return a.id == b.id }) {
		r.log.Printf("home %s: revision %d serves %s; %d filters", reg.remote, msg.Revision, strings.Join(next.names, ", "), len(next.filters))
	}
	for t := range touched {
		select {
		case t.notify <- struct{}{}:
		default:
		}
	}
	return nil
}

// checkNames returns the names this registration may not serve, with why.
func (r *Relay) checkNames(ctx context.Context, reg *registration, names []string) map[string]string {
	refused := map[string]string{}
	var mu sync.Mutex
	var wg sync.WaitGroup
	sem := make(chan struct{}, nameChecks)
	for _, n := range names {
		wg.Go(func() {
			sem <- struct{}{}
			defer func() { <-sem }()
			if reason := r.checkName(ctx, reg, n); reason != "" {
				mu.Lock()
				refused[n] = reason
				mu.Unlock()
			}
		})
	}
	wg.Wait()
	return refused
}

func (r *Relay) checkName(ctx context.Context, reg *registration, name string) string {
	if !r.checksNames() {
		return ""
	}
	if !covers(reg.certNames, name) {
		return "the certificate this tunnel presented does not cover " + name
	}
	if !allowed(name, r.cfg.AllowSuffixes) {
		return "this relay only accepts names under " + strings.Join(r.cfg.AllowSuffixes, ", ")
	}
	if !r.pointsHere(ctx, name) {
		if a := reg.applied.Load(); a == nil || a.refused[name] == "" {
			r.log.Printf("a client at %s representing %s was refused because the dns entries for %s do not point to this host", reg.remote, name, name)
		}
		hint := name
		if base, ok := strings.CutPrefix(name, "*."); ok {
			hint = "_bouncer-check." + base + " or " + base
		}
		return fmt.Sprintf("DNS for %s does not point to this relay; add an A or AAAA record with the relay's public address", hint)
	}
	cctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	if err := caa.Check(cctx, r.cfg.CAAResolver, name, "", ""); err != nil {
		return err.Error()
	}
	return ""
}

func (r *Relay) pointsHere(ctx context.Context, name string) bool {
	ctx, cancel := context.WithTimeout(ctx, dnsTimeout)
	defer cancel()
	candidates := []string{name}
	if base, ok := strings.CutPrefix(name, "*."); ok {
		candidates = []string{"_bouncer-check." + base, base}
	}
	for _, host := range candidates {
		addrs, err := r.cfg.LookupIP(ctx, host)
		if err != nil {
			continue
		}
		for _, a := range addrs {
			if r.publicIPs[a.Unmap()] {
				return true
			}
		}
	}
	return false
}

func (r *Relay) unregister(reg *registration) {
	r.mu.Lock()
	delete(r.regs, reg)
	touched := map[*registration]bool{}
	if a := reg.applied.Load(); a != nil {
		for _, n := range a.names {
			r.claims[n] = slices.DeleteFunc(r.claims[n], func(o *registration) bool { return o == reg })
			if len(r.claims[n]) == 0 {
				delete(r.claims, n)
			}
			for _, o := range r.claims[n] {
				touched[o] = true
			}
		}
	}
	r.mu.Unlock()
	for t := range touched {
		select {
		case t.notify <- struct{}{}:
		default:
		}
	}
}

// owner is the newest registration claiming name. r.mu must be held.
func (r *Relay) owner(name string) *registration {
	var best *registration
	for _, o := range r.claims[name] {
		if best == nil || o.seq > best.seq {
			best = o
		}
	}
	return best
}

// lookup finds the home for a visitor's server name: an exact name first,
// then a wildcard one label up.
func (r *Relay) lookup(host string) (*registration, *applied) {
	host = sni.Normalize(host)
	if host == "" || strings.Contains(host, "*") {
		return nil, nil
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	reg := r.owner(host)
	if reg == nil {
		if _, parent, ok := strings.Cut(host, "."); ok {
			reg = r.owner("*." + parent)
		}
	}
	if reg == nil {
		return nil, nil
	}
	return reg, reg.applied.Load()
}

func (r *Relay) status(reg *registration, a *applied) []tunnel.NameState {
	r.mu.RLock()
	defer r.mu.RUnlock()
	out := make([]tunnel.NameState, 0, len(a.order))
	for _, n := range a.order {
		switch reason, bad := a.refused[n]; {
		case bad:
			out = append(out, tunnel.NameState{Name: n, State: tunnel.Refused, Reason: clipReason(reason, 400)})
		case r.owner(n) == reg:
			out = append(out, tunnel.NameState{Name: n, State: tunnel.Accepted})
		default:
			out = append(out, tunnel.NameState{Name: n, State: tunnel.Taken, Reason: "a newer tunnel registered it; this one gets it back if that one disconnects"})
		}
	}
	return out
}

func clipReason(s string, maxBytes int) string {
	if len(s) <= maxBytes {
		return s
	}
	return s[:maxBytes-3] + "..."
}

func (reg *registration) counters(a *applied) tunnel.Counters {
	c := tunnel.Counters{
		Connections: reg.connections.Load(),
		Active:      reg.active.Load(),
		BytesIn:     reg.bytesIn.Load(),
		BytesOut:    reg.bytesOut.Load(),
	}
	if a != nil && len(a.filters) > 0 {
		c.Filtered = map[string]uint64{}
		for _, f := range a.filters {
			c.Filtered[f.id] = f.dropped.Load()
		}
	}
	return c
}

// writeLoop sends a status when the registration or its names' ownership
// changes, and every CounterInterval at most, counters that have changed and
// whether the relay has closed to new visitors.
func (r *Relay) writeLoop(reg *registration) {
	t := time.NewTicker(r.cfg.CounterInterval)
	defer t.Stop()
	var lastRev uint64
	var lastStatus []tunnel.NameState
	var lastCounters tunnel.Counters
	var lastClosed time.Time
	for {
		select {
		case <-reg.conn.Context().Done():
			return
		case <-reg.notify:
			a := reg.applied.Load()
			if a == nil {
				continue
			}
			st := r.status(reg, a)
			if a.revision != lastRev || !slices.Equal(st, lastStatus) {
				r.send(reg, tunnel.Reply{Type: tunnel.ReplyStatus, Revision: a.revision, Names: st})
				lastRev, lastStatus = a.revision, st
			}
		case <-t.C:
			c := reg.counters(reg.applied.Load())
			if c.Connections != lastCounters.Connections || c.Active != lastCounters.Active ||
				c.BytesIn != lastCounters.BytesIn || c.BytesOut != lastCounters.BytesOut || !maps.Equal(c.Filtered, lastCounters.Filtered) {
				r.send(reg, tunnel.Reply{Type: tunnel.ReplyCounters, Counters: &c})
				lastCounters = c
			}
			// A home takes nothing before its first status.
			until := r.breaker.closedUntil()
			if left := time.Until(until); left > 0 && lastRev > 0 && until != lastClosed {
				r.send(reg, tunnel.Reply{Type: tunnel.ReplyClosed, ClosedFor: int64((left + time.Second - 1) / time.Second)})
				lastClosed = until
			}
		}
	}
}
