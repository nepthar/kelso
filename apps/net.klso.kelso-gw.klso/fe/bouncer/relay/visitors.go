package relay

import (
	"context"
	"net"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/bouncer/internal/visit"
	"github.com/nepthar/kelso/bouncer/tunnel"
	"github.com/quic-go/quic-go"
)

type visitor struct {
	net.Conn
	visit.Visitor
	started time.Time
	last    atomic.Int64 // nanoseconds since started
	ctx     context.Context
	stop    context.CancelFunc
}

func (v *visitor) progress() {
	// The two copy directions can finish in either order.
	now := time.Since(v.started).Nanoseconds()
	for {
		last := v.last.Load()
		if now <= last || v.last.CompareAndSwap(last, now) {
			return
		}
	}
}

func (r *Relay) add(c net.Conn) *visitor {
	v := &visitor{Conn: c}
	v.IP = c.RemoteAddr().(*net.TCPAddr).AddrPort().Addr().Unmap()
	address := visit.Address(v.IP)
	var u visit.Usage
	r.mu.Lock()
	for other := range r.visitors {
		same := address.Contains(other.IP)
		if same {
			u.Open++
		}
		if other.Name == "" {
			u.AllPending++
			if same {
				u.Pending++
			}
		}
	}
	why := visit.Add(u)
	if why != (visit.Reason{}) {
		r.countLocked(v, why)
		r.mu.Unlock()
		r.closeVisitor(v, why)
		return nil
	}
	r.visitors[v] = true
	r.mu.Unlock()
	return v
}

func (r *Relay) route(v *visitor, name string) (*quic.Conn, visit.Reason) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.visitors[v] {
		return nil, visit.Closed
	}
	v.Name = name
	if why := visit.Route(v.Visitor, r.state, r.active >= visit.Limit(r.state, r.cfg.Slots)); why != (visit.Reason{}) {
		return nil, why
	}
	v.ctx, v.stop = context.WithCancel(r.home.Context())
	r.active++
	v.started = time.Now()
	return r.home, visit.Reason{}
}

// Only the winner of a race between EOF, eviction and disconnect counts a close.
func (r *Relay) finish(v *visitor, why visit.Reason) {
	r.mu.Lock()
	if !r.visitors[v] {
		r.mu.Unlock()
		return
	}
	delete(r.visitors, v)
	if !v.started.IsZero() {
		r.active--
		if why == (visit.Reason{}) && (v.ctx.Err() != nil || r.state == nil) {
			why = visit.Closed
		}
	}
	r.countLocked(v, why)
	r.mu.Unlock()
	r.closeVisitor(v, why)
}

func (r *Relay) countLocked(v *visitor, why visit.Reason) {
	reason := why.Closed
	if why.Filter != "" {
		r.pending.Dropped[why.Filter]++
		reason = "blocked"
	} else if why.Closed != "" {
		r.pending.Closed[why.Closed]++
	} else {
		return
	}
	if v.started.IsZero() && len(r.pending.Refusals) < r.cfg.Refusals {
		r.pending.Refusals = append(r.pending.Refusals, tunnel.Refusal{
			Time: time.Now().UTC(), IP: v.IP, Name: v.Name, Reason: reason, Rule: why.Filter,
		})
	}
}

func (r *Relay) closeVisitor(v *visitor, why visit.Reason) {
	if v.stop != nil {
		v.stop()
	}
	v.Close()
	if r.cfg.Verbose {
		r.cfg.Logger.Printf("%s %s closed %+v", v.IP, v.Name, why)
	}
}

// Once routed, only the atomic activity timestamp changes.
func (r *Relay) activeVisitorsLocked() []*visitor {
	active := make([]*visitor, 0, r.active)
	for v := range r.visitors {
		if !v.started.IsZero() {
			active = append(active, v)
		}
	}
	return active
}

func (r *Relay) sweep(now time.Time) {
	r.mu.Lock()
	state, active := r.state, r.activeVisitorsLocked()
	r.mu.Unlock()

	for _, v := range active {
		why := visit.Closed
		if state != nil {
			idle := now.Sub(v.started) - time.Duration(v.last.Load())
			why = visit.ToClose(v.Visitor, *state, idle)
		}
		if why != (visit.Reason{}) {
			r.finish(v, why)
		}
	}
}

func (r *Relay) forward(v *visitor) {
	v.SetReadDeadline(time.Now().Add(3 * time.Second))
	name, hello := hostname(v)
	v.SetReadDeadline(time.Time{})
	if name == "" {
		r.finish(v, visit.NoHostname)
		return
	}
	q, why := r.route(v, name)
	if q == nil {
		r.finish(v, why)
		return
	}
	ctx, cancel := context.WithTimeout(v.ctx, tunnel.StreamWait)
	defer cancel()
	s, err := q.OpenStreamSync(ctx)
	if err != nil {
		r.finish(v, visit.Closed)
		return
	}
	deadline, _ := ctx.Deadline()
	s.SetWriteDeadline(deadline)
	err = tunnel.WriteAddress(s, v.RemoteAddr().(*net.TCPAddr).AddrPort())
	if err == nil {
		_, err = s.Write(hello)
	}
	if err != nil {
		s.CancelRead(1)
		s.CancelWrite(1)
		r.finish(v, visit.Closed)
		return
	}
	s.SetWriteDeadline(time.Time{})
	cancel()
	stream := tunnel.NewStreamConn(s, q.LocalAddr(), q.RemoteAddr())
	tunnel.Pipe(v.ctx, v.Conn, stream, v.progress)
	r.finish(v, visit.Reason{})
}
