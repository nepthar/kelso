package relay

import (
	"context"
	"net"
	"net/netip"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

const reapInterval = time.Second
const burstBytes = 32 << 10

type addressUsage struct {
	connections      int
	peeking          int // of those, without a ClientHello yet
	mbps             int
	mu               sync.Mutex
	upload, download time.Time
}

func (u *addressUsage) cost(n int) time.Duration {
	return time.Duration(n) * 8 * time.Microsecond / time.Duration(u.mbps)
}

// Only called after the last connection leaves. Reconnecting must not refill the burst.
func (u *addressUsage) replenished(now time.Time) bool {
	if u.mbps == 0 {
		return true
	}
	cutoff := now.Add(-u.cost(burstBytes))
	return !u.upload.After(cutoff) && !u.download.After(cutoff)
}

func (u *addressUsage) reserve(now time.Time, toHome bool, n int) time.Time {
	u.mu.Lock()
	defer u.mu.Unlock()
	next := &u.download
	if toHome {
		next = &u.upload
	}

	if earliest := now.Add(-u.cost(burstBytes)); next.Before(earliest) {
		*next = earliest
	}
	*next = next.Add(u.cost(n))
	return *next
}

type visitor struct {
	usage      *addressUsage
	cancel     context.CancelFunc
	addr       netip.AddrPort
	host       string
	start      time.Time
	reg        *registration
	conn, home net.Conn
	stats      *stats

	toHome, toVisitor traffic
}

type traffic struct {
	bytes   atomic.Int64
	last    atomic.Int64 // nanoseconds since the visitor connected
	writing atomic.Bool
	pacing  atomic.Bool
}

type activity struct {
	last, writingHome, writingVisitor, pacingVisitor time.Time
	pacing                                           bool
}

func (v *visitor) direction(toHome bool) *traffic {
	if toHome {
		return &v.toHome
	}
	return &v.toVisitor
}

func (v *visitor) Writing(ctx context.Context, toHome bool, n int) {
	d := v.direction(toHome)
	if v.usage.mbps > 0 {
		until := v.usage.reserve(time.Now(), toHome, n)
		// Pacing is neither idle time nor a blocked socket write.
		if wait := time.Until(until); wait > 0 {
			d.last.Store(int64(time.Since(v.start)))
			d.pacing.Store(true)
			defer d.pacing.Store(false)
			select {
			case <-ctx.Done():
				return
			case <-time.After(wait):
			}
		}
	}
	// Store last before writing=true and load it after writing in activity, or a new write can look stuck.
	d.last.Store(int64(time.Since(v.start)))
	d.writing.Store(true)
}

func (v *visitor) Written(toHome bool, n int) {
	d := v.direction(toHome)
	d.last.Store(int64(time.Since(v.start)))
	d.writing.Store(false)
	d.bytes.Add(int64(n))
	if toHome {
		v.reg.bytesIn.Add(uint64(n))
		v.stats.bytesIn.Add(int64(n))
	} else {
		v.reg.bytesOut.Add(uint64(n))
		v.stats.bytesOut.Add(int64(n))
	}
}

func (v *visitor) activity() activity {
	upload, download := v.toHome.pacing.Load(), v.toVisitor.pacing.Load()
	home, visitor := v.toHome.writing.Load(), v.toVisitor.writing.Load()
	in, out := time.Duration(v.toHome.last.Load()), time.Duration(v.toVisitor.last.Load())
	a := activity{last: v.start.Add(max(in, out)), pacing: upload || download}
	if download {
		a.pacingVisitor = v.start.Add(out)
	}
	if home {
		a.writingHome = v.start.Add(in)
	}
	if visitor {
		a.writingVisitor = v.start.Add(out)
	}
	return a
}

// Both waits stop us draining the tunnel, but only a socket write can be stuck.
func (a activity) downstreamWait() time.Time {
	if !a.pacingVisitor.IsZero() {
		return a.pacingVisitor
	}
	return a.writingVisitor
}

type snapshot struct {
	v *visitor
	activity
}

type ruleset map[*registration]*applied

func (r *Relay) snapshot() ([]snapshot, ruleset, time.Time) {
	r.visitorsMu.Lock()
	defer r.visitorsMu.Unlock()
	now := time.Now()
	for key, u := range r.byAddress {
		if u.connections == 0 && u.replenished(now) {
			delete(r.byAddress, key)
		}
	}
	rules := make(ruleset)
	all := make([]snapshot, 0, len(r.visitors))
	for v := range r.visitors {
		if _, ok := rules[v.reg]; !ok {
			rules[v.reg] = v.reg.applied.Load()
		}
		all = append(all, snapshot{v, v.activity()})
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
		case !s.pacing && overdue(s.last):
			closeList = append(closeList, decision{s.v, "idle", nil})
		case !s.downstreamWait().IsZero() && now.Sub(s.downstreamWait()) >= reapInterval:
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
		slices.SortFunc(group, func(a, b snapshot) int { return a.downstreamWait().Compare(b.downstreamWait()) })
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
	v.cancel()
	r.verbosef("visitor %s -> %s closed: %s", v.addr, v.host, d.reason)
}
