package tunnel

import (
	"cmp"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"log"
	"maps"
	"net"
	"net/netip"
	"reflect"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/quic-go/quic-go"
)

type Config struct {
	Relay, Key string
	LookupIP   func(context.Context, string) ([]netip.Addr, error)
	Logger     *log.Logger
	Dropped    func(string, uint64)
}

type Status struct {
	Report
	Since time.Time
	Error string
	Sent  []string
}

type Client struct {
	cfg     Config
	cancel  context.CancelFunc
	done    <-chan struct{}
	conns   chan net.Conn
	changed chan struct{}
	state   atomic.Pointer[State]
	mu      sync.Mutex
	status  Status
}

func CheckAddress(addr string) error {
	host, p, err := net.SplitHostPort(addr)
	if port, e := strconv.ParseUint(p, 10, 16); err != nil || host == "" || e != nil || port == 0 {
		return fmt.Errorf("invalid relay address %q, expected host:port", addr)
	}
	return nil
}

func Start(parent context.Context, cfg Config) (*Client, error) {
	if err := CheckKey(cfg.Key); err != nil {
		return nil, err
	}
	if err := CheckAddress(cfg.Relay); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithCancel(parent)
	c := &Client{cfg: cfg, cancel: cancel, done: ctx.Done(), conns: make(chan net.Conn), changed: make(chan struct{}, 1)}
	// Closed until the first Set: the relay refuses a State with no admission.
	c.state.Store(&State{Admission: Close()})
	c.status.Closed = map[string]uint64{}
	c.status.Dropped = map[string]uint64{}
	go c.run(ctx)
	return c, nil
}

// Set takes ownership of an immutable snapshot. A slow writer only needs the latest one.
func (c *Client) Set(s State) error {
	if err := s.Validate(); err != nil {
		return err
	}
	if !reflect.DeepEqual(*c.state.Load(), s) {
		c.state.Store(&s)
		select {
		case c.changed <- struct{}{}:
		default:
		}
	}
	return nil
}

func (c *Client) Status() Status {
	c.mu.Lock()
	s := c.status
	s.Closed = maps.Clone(s.Closed)
	s.Dropped = maps.Clone(s.Dropped)
	c.mu.Unlock()
	s.Sent = slices.Clone(s.Sent)
	return s
}

func (c *Client) Accept() (net.Conn, error) {
	select {
	case v := <-c.conns:
		return v, nil
	case <-c.done:
		return nil, net.ErrClosed
	}
}

func (c *Client) Close() error { c.cancel(); return nil }

type relayAddr string

func (a relayAddr) Network() string { return "bouncer" }

func (a relayAddr) String() string { return string(a) }

func (c *Client) Addr() net.Addr { return relayAddr(c.cfg.Relay) }

const takeoverWait = 5 * time.Minute

func retry(err error, previous time.Duration) (time.Duration, string) {
	if previous == takeoverWait {
		previous = 0
	}
	delay := min(30*time.Second, max(time.Second, previous*2))
	var app *quic.ApplicationError
	var te *quic.TransportError
	var idle *quic.IdleTimeoutError
	var handshake *quic.HandshakeTimeoutError
	switch {
	case errors.As(err, &app):
		switch app.ErrorCode {
		case KeyRefused:
			return delay, errKeyRefused.Error()
		case TakenOver:
			return takeoverWait, "another gateway took over this relay"
		case InvalidState:
			return delay, app.ErrorMessage
		}
		if app.Remote {
			return delay, cmp.Or(app.ErrorMessage, "the relay closed the tunnel, it may be restarting")
		}
	case errors.As(err, &idle) || errors.As(err, &handshake):
		return delay, "the relay stopped answering, check the UDP port and firewall"
	case errors.As(err, &te) && te.ErrorCode == 0x100+120:
		return delay, "relay protocol changed, run the setup command again"
	}
	return delay, err.Error()
}

func (c *Client) run(ctx context.Context) {
	var delay time.Duration
	for ctx.Err() == nil {
		err := c.connect(ctx)
		if ctx.Err() != nil {
			return
		}
		c.mu.Lock()
		if !c.status.Since.IsZero() {
			delay = 0
		}
		wait, msg := retry(err, delay)
		changed := msg != c.status.Error
		c.status.Error = msg
		c.status.Since = time.Time{}
		c.status.Sent = nil
		c.status.Visitors, c.status.Limit = 0, 0
		c.mu.Unlock()
		if changed && c.cfg.Logger != nil {
			c.cfg.Logger.Print(msg)
		}
		delay = wait
		select {
		case <-ctx.Done():
			return
		case <-time.After(wait):
		}
	}
}

func (c *Client) dial(ctx context.Context) (*quic.Conn, error) {
	host, port, _ := net.SplitHostPort(c.cfg.Relay)
	lookup := c.cfg.LookupIP
	if lookup == nil {
		lookup = func(ctx context.Context, name string) ([]netip.Addr, error) {
			return net.DefaultResolver.LookupNetIP(ctx, "ip", name)
		}
	}
	timeout, cancel := context.WithTimeout(ctx, 10*time.Second)
	ips, err := lookup(timeout, host)
	cancel()
	if err != nil {
		return nil, err
	}
	slices.SortStableFunc(ips, func(a, b netip.Addr) int { return cmp.Compare(a.Unmap().BitLen(), b.Unmap().BitLen()) })
	// The TLS exporter proof authenticates the relay before it sees State.
	conf := &tls.Config{NextProtos: []string{ALPN}, InsecureSkipVerify: true}
	err = fmt.Errorf("no addresses for %s", host)
	for _, ip := range ips {
		var q *quic.Conn
		q, err = quic.DialAddr(ctx, net.JoinHostPort(ip.Unmap().String(), port), conf, QUICConfig(MaxSlots, true))
		if err == nil || ctx.Err() != nil {
			return q, err
		}
	}
	return nil, err
}

func (c *Client) connect(ctx context.Context) error {
	q, err := c.dial(ctx)
	if err != nil {
		return err
	}
	closeConn := func() { q.CloseWithError(0, "") }
	stop := context.AfterFunc(ctx, closeConn)
	defer stop()
	var writer sync.WaitGroup
	defer writer.Wait()
	defer closeConn()
	s, err := q.OpenStream()
	if err != nil {
		return err
	}
	s.SetDeadline(time.Now().Add(StreamWait))
	if err := Authenticate(q, s, c.cfg.Key, HomeSide); err != nil {
		return err
	}
	s.SetDeadline(time.Time{})
	go c.accept(q)
	writer.Go(func() { c.send(q, s) })
	reader := NewMessageReader(s)
	for {
		var r Report
		if err := reader.Read(&r); err != nil {
			return err
		}
		c.record(r)
	}
}

func (c *Client) send(q *quic.Conn, s *quic.Stream) {
	var sent *State
	for {
		state := c.state.Load()
		if state != sent {
			s.SetWriteDeadline(time.Now().Add(10 * time.Second))
			if err := WriteMessage(s, state); err != nil {
				q.CloseWithError(0, "cannot send state")
				return
			}
			c.mu.Lock()
			c.status.Sent = state.Names
			c.mu.Unlock()
			sent = state
		}
		select {
		case <-q.Context().Done():
			return
		case <-c.changed:
		}
	}
}

func (c *Client) record(r Report) {
	c.mu.Lock()
	s := &c.status
	connected := s.Since.IsZero()
	if connected {
		s.Since = time.Now()
		s.Error = ""
	}
	s.Version, s.Slots, s.Limit, s.Visitors = r.Version, r.Slots, r.Limit, r.Visitors
	for k, n := range r.Closed {
		s.Closed[k] += n
	}
	for k, n := range r.Dropped {
		s.Dropped[k] += n
	}
	c.mu.Unlock()
	if connected && c.cfg.Logger != nil {
		c.cfg.Logger.Print("connected")
	}
	if c.cfg.Dropped != nil {
		for id, n := range r.Dropped {
			c.cfg.Dropped(id, n)
		}
	}
}

func (c *Client) accept(q *quic.Conn) {
	for {
		s, err := q.AcceptStream(q.Context())
		if err != nil {
			return
		}
		go func() {
			s.SetReadDeadline(time.Now().Add(StreamWait))
			a, err := readAddress(s)
			if err != nil {
				s.CancelRead(1)
				s.CancelWrite(1)
				return
			}
			s.SetReadDeadline(time.Time{})
			v := NewStreamConn(s, q.LocalAddr(), net.TCPAddrFromAddrPort(a))
			select {
			case c.conns <- v:
			case <-q.Context().Done():
				v.Close()
			case <-time.After(StreamWait):
				v.Close()
			}
		}()
	}
}
