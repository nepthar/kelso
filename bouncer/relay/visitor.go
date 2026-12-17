package relay

import (
	"context"
	"net"
	"net/netip"
	"slices"
	"sync"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

const reapInterval = time.Second

type visitor struct {
	addr       netip.AddrPort
	host       string
	start      time.Time
	reg        *registration
	conn, home net.Conn
	stats      *stats

	mu sync.Mutex
	activity
}

type activity struct {
	last, writingHome, writingVisitor time.Time
	in, out                           int64
}

func (v *visitor) Writing(toHome bool) {
	v.mu.Lock()
	defer v.mu.Unlock()
	v.last = time.Now()
	if toHome {
		v.writingHome = v.last
	} else {
		v.writingVisitor = v.last
	}
}

func (v *visitor) Written(toHome bool, n int) {
	v.mu.Lock()
	defer v.mu.Unlock()
	v.last = time.Now()
	if toHome {
		v.writingHome = time.Time{}
		v.in += int64(n)
		v.reg.bytesIn.Add(uint64(n))
		v.stats.bytesIn.Add(int64(n))
	} else {
		v.writingVisitor = time.Time{}
		v.out += int64(n)
		v.reg.bytesOut.Add(uint64(n))
		v.stats.bytesOut.Add(int64(n))
	}
}

type snapshot struct {
	v *visitor
	activity
}

type ruleset map[*registration]*applied

func (r *Relay) snapshot() ([]snapshot, ruleset, time.Time) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	r.visitorsMu.Lock()
	defer r.visitorsMu.Unlock()
	now := time.Now()
	rules := make(ruleset)
	all := make([]snapshot, 0, len(r.visitors))
	for v := range r.visitors {
		if _, ok := rules[v.reg]; !ok {
			rules[v.reg] = v.reg.applied.Load()
		}
		v.mu.Lock()
		all = append(all, snapshot{v, v.activity})
		v.mu.Unlock()
	}
	return all, rules, now
}

type decision struct {
	v      *visitor
	reason string
	filter *filter
}

func toClose(all []snapshot, rules ruleset, now time.Time, idle time.Duration) []decision {
	var closeList []decision
	stalled := make(map[*registration][]snapshot)
	overdue := func(since time.Time) bool {
		return idle > 0 && !since.IsZero() && now.Sub(since) >= idle
	}
	for _, s := range all {
		f := rules[s.v.reg].match(s.v.addr.Addr().Unmap(), s.v.host, now)
		switch {
		case f != nil:
			closeList = append(closeList, decision{s.v, "filtered", f})
		case overdue(s.writingVisitor) || overdue(s.writingHome):
			closeList = append(closeList, decision{s.v, "stuck", nil})
		case overdue(s.last):
			closeList = append(closeList, decision{s.v, "idle", nil})
		case !s.writingVisitor.IsZero() && now.Sub(s.writingVisitor) >= reapInterval:
			stalled[s.v.reg] = append(stalled[s.v.reg], s)
		}
	}

	// quic-go doesn't expose unread bytes. Budget one full stream window
	// per sustained downstream stall and leave an eighth for other streams.
	const keep = tunnel.StreamsPerWindow * 7 / 8
	for _, group := range stalled {
		if len(group) <= keep {
			continue
		}
		slices.SortFunc(group, func(a, b snapshot) int { return a.writingVisitor.Compare(b.writingVisitor) })
		for _, s := range group[:len(group)-keep] {
			closeList = append(closeList, decision{s.v, "tunnel pressure", nil})
		}
	}
	return closeList
}

func (r *Relay) reap(ctx context.Context) {
	ticker := time.NewTicker(reapInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			all, rules, now := r.snapshot()
			for _, d := range toClose(all, rules, now, r.cfg.IdleTimeout) {
				r.closeVisitor(d)
			}
		}
	}
}

func (r *Relay) untrack(v *visitor) bool {
	r.visitorsMu.Lock()
	defer r.visitorsMu.Unlock()
	open := r.visitors[v]
	delete(r.visitors, v)
	return open
}

func (r *Relay) closeVisitor(d decision) {
	v := d.v
	if !r.untrack(v) {
		return
	}
	if d.filter != nil {
		d.filter.dropped.Add(1)
		r.stats.filtered.Add(1)
	}
	_ = v.conn.Close()
	_ = v.home.Close()
	r.verbosef("visitor %s -> %s closed: %s", v.addr, v.host, d.reason)
}
