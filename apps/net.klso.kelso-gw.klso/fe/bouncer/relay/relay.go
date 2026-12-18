package relay

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"log"
	"net"
	"net/netip"
	"slices"
	"sync"
	"time"

	"github.com/nepthar/kelso/bouncer/internal/visit"
	"github.com/nepthar/kelso/bouncer/tunnel"
	"github.com/quic-go/quic-go"
)

const (
	DefaultSlots  = 256
	maxProofs     = 32
	sweepInterval = time.Second
)

type Config struct {
	TLSAddr, HTTPAddr, QUICAddr, Key string
	Slots                            int
	Verbose                          bool
	Logger                           *log.Logger
}

type Relay struct {
	cfg       Config
	tcp, http net.Listener
	udp       net.PacketConn
	quic      *quic.Listener
	mu        sync.Mutex
	proving   map[netip.Prefix]int
	proofs    int
	home      *quic.Conn
	state     *tunnel.State
	limit     int // visit.Limit of state, kept for route
	visitors  map[*visitor]bool
	active    int
	pending   tunnel.Report
	applying  bool // A periodic Report must not sample a partially swept State.
}

func New(cfg Config) (*Relay, error) {
	if err := tunnel.CheckKey(cfg.Key); err != nil {
		return nil, err
	}
	if cfg.Slots < 32 || cfg.Slots > tunnel.MaxSlots {
		return nil, errors.New("slots must be between 32 and 1024")
	}
	if cfg.Logger == nil {
		cfg.Logger = log.Default()
	}
	cert, err := selfSigned()
	if err != nil {
		return nil, err
	}
	lc := net.ListenConfig{Control: limitUnsent}
	lc.SetMultipathTCP(false) // Multipath sockets do not inherit TCP_NOTSENT_LOWAT.
	tcp, err := lc.Listen(context.Background(), "tcp", cfg.TLSAddr)
	if err != nil {
		return nil, err
	}
	http, err := lc.Listen(context.Background(), "tcp", cfg.HTTPAddr)
	if err != nil {
		tcp.Close()
		return nil, err
	}
	udp, err := net.ListenPacket("udp", cfg.QUICAddr)
	if err != nil {
		tcp.Close()
		http.Close()
		return nil, err
	}
	q, err := quic.Listen(udp, &tls.Config{Certificates: []tls.Certificate{cert}, NextProtos: []string{tunnel.ALPN}}, tunnel.QUICConfig(cfg.Slots, false))
	if err != nil {
		tcp.Close()
		http.Close()
		udp.Close()
		return nil, err
	}
	return &Relay{cfg: cfg, tcp: tcp, http: http, quic: q, udp: udp, visitors: map[*visitor]bool{}, proving: map[netip.Prefix]int{}, pending: emptyReport()}, nil
}

func (r *Relay) TLSAddr() string { return r.tcp.Addr().String() }

func (r *Relay) HTTPAddr() string { return r.http.Addr().String() }

func (r *Relay) QUICAddr() string { return r.quic.Addr().String() }

func (r *Relay) currentState() *tunnel.State {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.state
}

func (r *Relay) HasRoute(name string) bool {
	state := r.currentState()
	return state != nil && slices.Contains(state.Names, name)
}

func (r *Relay) Run(parent context.Context) error {
	ctx, cancel := context.WithCancelCause(parent)
	defer cancel(nil)
	defer r.udp.Close()
	var accepts, wg sync.WaitGroup
	serve := func(l net.Listener, handle func(*visitor)) {
		for {
			c, err := l.Accept()
			if err != nil {
				cancel(err)
				return
			}
			if v := r.add(c); v != nil {
				wg.Go(func() { handle(v) })
			}
		}
	}
	accepts.Go(func() { serve(r.tcp, r.forward) })
	accepts.Go(func() { serve(r.http, r.redirect) })
	sweeps := time.NewTicker(sweepInterval)
	defer sweeps.Stop()
	wg.Go(func() {
		for {
			select {
			case <-ctx.Done():
				return
			case now := <-sweeps.C:
				r.sweep(now)
			}
		}
	})
	for {
		q, err := r.quic.Accept(ctx)
		if err != nil {
			cancel(err)
			r.tcp.Close()
			r.http.Close()
			r.quic.Close()
			accepts.Wait()
			r.mu.Lock()
			var all []*visitor
			for v := range r.visitors {
				all = append(all, v)
			}
			r.mu.Unlock()
			for _, v := range all {
				r.finish(v, visit.NoHome)
			}
			wg.Wait()
			if parent.Err() != nil {
				return nil
			}
			return context.Cause(ctx)
		}
		addr := visit.Address(q.RemoteAddr().(*net.UDPAddr).AddrPort().Addr())
		r.mu.Lock()
		ok := r.proofs < maxProofs && r.proving[addr] < 4
		if ok {
			r.proofs++
			r.proving[addr]++
		}
		r.mu.Unlock()
		if !ok {
			q.CloseWithError(0, "relay busy")
			continue
		}
		wg.Go(func() { r.control(ctx, q, addr, sweeps) })
	}
}

func (r *Relay) control(ctx context.Context, q *quic.Conn, addr netip.Prefix, sweeps *time.Ticker) {
	stop := context.AfterFunc(ctx, func() { q.CloseWithError(0, "") })
	defer stop()
	proof, cancel := context.WithTimeout(ctx, tunnel.StreamWait)
	deadline, _ := proof.Deadline()
	s, err := q.AcceptStream(proof)
	if err == nil {
		s.SetDeadline(deadline)
		err = tunnel.Authenticate(q, s, r.cfg.Key, tunnel.RelaySide)
	}
	cancel()
	r.mu.Lock()
	r.proofs--
	r.proving[addr]--
	if r.proving[addr] == 0 {
		delete(r.proving, addr)
	}
	r.mu.Unlock()
	if err != nil {
		q.CloseWithError(tunnel.KeyRefused, "")
		return
	}
	r.replace(nil, q)
	defer r.replace(q, nil)
	s.SetReadDeadline(time.Now().Add(10 * time.Second))
	reader := tunnel.NewMessageReader(s)
	updates := make(chan struct{}, 1)
	var writer sync.WaitGroup
	writer.Go(func() { r.reports(q, s, updates) })
	defer writer.Wait()
	for {
		var state tunnel.State
		err := reader.Read(&state)
		if err == nil {
			err = state.Validate()
		}
		if err != nil {
			q.CloseWithError(tunnel.InvalidState, fmt.Sprintf("%.256s", err))
			return
		}
		r.mu.Lock()
		if r.home != q {
			r.mu.Unlock()
			return
		}
		limit := visit.Limit(&state, r.cfg.Slots)
		r.state, r.limit = &state, limit
		r.applying = true
		r.mu.Unlock()
		s.SetReadDeadline(time.Time{})
		r.sweep(time.Now())
		sweeps.Reset(sweepInterval)
		r.mu.Lock()
		if r.home != q {
			r.mu.Unlock()
			return
		}
		r.applying = false
		r.mu.Unlock()
		select {
		case updates <- struct{}{}:
		default:
		}
		r.cfg.Logger.Printf("serving %d names with %d filters, %s", len(state.Names), len(state.Filters), admitting(state.Admission, limit))
	}
}

// An old reader returning after takeover must never clear the new State.
func (r *Relay) replace(leaving, next *quic.Conn) {
	r.mu.Lock()
	if leaving != nil && r.home != leaving {
		r.mu.Unlock()
		return
	}
	old := r.home
	r.home, r.state, r.limit = next, nil, 0
	r.applying = false
	lost := r.activeVisitorsLocked()
	r.mu.Unlock()
	for _, v := range lost {
		r.finish(v, visit.NoHome)
	}
	if old != nil {
		if next != nil {
			old.CloseWithError(tunnel.TakenOver, "another home connected")
		}
		r.cfg.Logger.Print("home disconnected")
	}
	if next != nil {
		r.cfg.Logger.Print("home connected")
	}
}

func admitting(a *tunnel.Admission, limit int) string {
	if a.Closed() {
		return "closed by home"
	}
	return fmt.Sprintf("limit %d", limit)
}

func emptyReport() tunnel.Report {
	return tunnel.Report{Version: tunnel.Version, Closed: map[string]uint64{}, Dropped: map[string]uint64{}}
}

func (r *Relay) reports(q *quic.Conn, s *quic.Stream, updates <-chan struct{}) {
	tick := time.NewTicker(5 * time.Second)
	defer tick.Stop()
	last := -1
	for {
		var updated bool
		select {
		case <-q.Context().Done():
			return
		case <-updates:
			updated = true
		case <-tick.C:
		}
		r.mu.Lock()
		if r.home != q {
			r.mu.Unlock()
			return
		}
		p := r.pending
		if r.state == nil || r.applying || !updated && last == r.active && len(p.Closed)+len(p.Dropped) == 0 {
			r.mu.Unlock()
			continue
		}
		p.Slots, p.Limit, p.Visitors = r.cfg.Slots, r.limit, r.active
		r.pending = emptyReport()
		r.mu.Unlock()
		last = p.Visitors
		s.SetWriteDeadline(time.Now().Add(5 * time.Second))
		if err := tunnel.WriteMessage(s, p); err != nil {
			r.mu.Lock()
			for id, n := range p.Dropped {
				r.pending.Dropped[id] += n
			}
			for k, n := range p.Closed {
				r.pending.Closed[k] += n
			}
			r.mu.Unlock()
			q.CloseWithError(0, "cannot send report")
			return
		}
	}
}
