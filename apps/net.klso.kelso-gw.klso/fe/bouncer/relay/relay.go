// Package relay is Bouncer's public side: it accepts QUIC tunnels from homes
// that know its key, and routes visitors' TLS connections to them by server
// name without terminating TLS. With AllowSuffixes, a home must also prove
// control of its names with a certificate. All state lives in memory and is
// rebuilt when homes reconnect.
package relay

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/netip"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/bouncer/caa"
	"github.com/nepthar/kelso/bouncer/proxyproto"
	"github.com/nepthar/kelso/bouncer/sni"
	"github.com/nepthar/kelso/bouncer/tunnel"
	"github.com/quic-go/quic-go"
)

const (
	DefaultIdleTimeout     = 2 * time.Minute
	DefaultStatsInterval   = time.Hour
	DefaultMaxConns        = 512
	DefaultMaxConnsPerAddr = 48
	DefaultCounterInterval = 5 * time.Second
	DefaultSNITimeout      = 3 * time.Second
	dnsTimeout             = 3 * time.Second
	streamOpenWait         = 5 * time.Second
	nameChecks             = 8 // concurrent DNS/CAA checks per registration
	// A renewal overlaps two tunnels, and a dead one lingers until MaxIdle.
	maxTunnelsPerKey = 4
	// Connections that have not yet proved the key. They hold no -max-tunnels
	// slot, so these bound what strangers can make the relay hold.
	maxUnproven        = 32
	maxUnprovenPerAddr = 4
	// Visitors that have not yet said which home they want. They hold no
	// -max-conns slot, so connections that say nothing cannot fill the relay.
	maxPeeking        = 256
	maxPeekingPerAddr = 16
)

// authWait is how long a new connection has to prove the key. firstMessageWait
// is how long a tunnel then has to have a name accepted. Tests shorten them.
var (
	authWait         = 5 * time.Second
	firstMessageWait = 10 * time.Second
)

type Config struct {
	TLSAddr  string // visitors' TLS, e.g. :443
	QUICAddr string // homes' tunnels, e.g. :43010
	HTTPAddr string // HTTP to HTTPS redirects; empty disables
	Key      string // shared with every home; see tunnel.CheckKey

	// With AllowSuffixes, a home also needs a certificate from Roots (nil:
	// the system's) for each name, under a suffix, with DNS pointing at
	// PublicIPs (empty: detected) and CAA allowing only dns-01. Without it,
	// a home with the key may register any name.
	AllowSuffixes []string
	Roots         *x509.CertPool
	PublicIPs     []netip.Addr
	LookupIP      func(ctx context.Context, host string) ([]netip.Addr, error)
	CAAResolver   *caa.Resolver

	SNITimeout      time.Duration
	IdleTimeout     time.Duration
	StatsInterval   time.Duration
	CounterInterval time.Duration
	MaxConns        int
	MbpsPerAddr     int
	MaxConnsPerAddr int // an IPv6 address counts as its /64
	MaxTunnels      int
	Logger          *log.Logger
	Verbose         bool // log every visitor, not only homes, names and stats
}

type Relay struct {
	cfg        Config
	publicIPs  map[netip.Addr]bool
	tcp        net.Listener
	transport  *quic.Transport
	quic       *quic.Listener
	http       net.Listener
	httpServer *http.Server
	slots      chan struct{}
	log        *log.Logger
	stats      stats
	wg         sync.WaitGroup

	visitorsMu sync.Mutex
	byAddress  map[netip.Prefix]*addressUsage // includes setup and HTTP redirects
	peeking    int
	visitors   map[*visitor]bool

	unprovenMu sync.Mutex
	unproven   map[netip.Prefix]int // connections that have not proved the key

	mu     sync.RWMutex
	seq    uint64
	regs   map[*registration]bool
	claims map[string][]*registration
}

type stats struct {
	bytesIn, bytesOut, total, refused, filtered atomic.Int64
	active                                      atomic.Int64
}

func New(cfg Config) (*Relay, error) {
	if cfg.SNITimeout == 0 {
		cfg.SNITimeout = DefaultSNITimeout
	}
	if cfg.CounterInterval == 0 {
		cfg.CounterInterval = DefaultCounterInterval
	}
	if cfg.MaxConns == 0 {
		cfg.MaxConns = DefaultMaxConns
	}
	if cfg.MaxConnsPerAddr == 0 {
		cfg.MaxConnsPerAddr = DefaultMaxConnsPerAddr
	}
	if cfg.MaxTunnels == 0 {
		cfg.MaxTunnels = 256
	}
	if cfg.SNITimeout < 0 || cfg.IdleTimeout < 0 || cfg.StatsInterval < 0 || cfg.CounterInterval < 0 || cfg.MbpsPerAddr < 0 || cfg.MaxConns < 0 || cfg.MaxConnsPerAddr < 0 || cfg.MaxTunnels < 0 {
		return nil, errors.New("timeouts, intervals and limits must not be negative")
	}
	if err := tunnel.CheckKey(cfg.Key); err != nil {
		return nil, err
	}
	for _, s := range cfg.AllowSuffixes {
		if !sni.ValidHostname(s) {
			return nil, fmt.Errorf("allowed suffix %q is not a domain", s)
		}
	}
	if cfg.Logger == nil {
		cfg.Logger = log.Default()
	}
	if cfg.CAAResolver == nil {
		cfg.CAAResolver = caa.Public
	}
	if cfg.LookupIP == nil {
		cfg.LookupIP = func(ctx context.Context, host string) ([]netip.Addr, error) {
			return net.DefaultResolver.LookupNetIP(ctx, "ip", host)
		}
	}

	r := &Relay{
		cfg:   cfg,
		slots: make(chan struct{}, cfg.MaxConns),
		log:   cfg.Logger,

		byAddress: map[netip.Prefix]*addressUsage{},
		visitors:  map[*visitor]bool{},
		unproven:  map[netip.Prefix]int{},
		regs:      map[*registration]bool{},
		claims:    map[string][]*registration{},
	}
	if r.checksNames() {
		ips := cfg.PublicIPs
		if len(ips) == 0 {
			var err error
			if ips, err = localIPs(); err != nil {
				return nil, fmt.Errorf("detect public IPs: %w", err)
			}
		}
		r.publicIPs = map[netip.Addr]bool{}
		for _, ip := range ips {
			r.publicIPs[ip.Unmap()] = true
		}
		if len(r.publicIPs) == 0 {
			return nil, errors.New("-allow-suffix checks that DNS points here, but this host has no public address on its interfaces; pass -public-ip")
		}
	}

	cert, err := selfSigned()
	if err != nil {
		return nil, fmt.Errorf("relay certificate: %w", err)
	}
	clientAuth := tls.NoClientCert
	if r.checksNames() {
		clientAuth = tls.RequestClientCert // verified once the key is proved
	}

	udp, err := net.ListenPacket("udp", cfg.QUICAddr)
	if err != nil {
		return nil, fmt.Errorf("listen QUIC %s: %w", cfg.QUICAddr, err)
	}
	r.transport = &quic.Transport{Conn: udp}
	r.quic, err = r.transport.Listen(&tls.Config{
		MinVersion:             tls.VersionTLS13,
		SessionTicketsDisabled: true,
		Certificates:           []tls.Certificate{cert},
		NextProtos:             []string{tunnel.ALPN},
		ClientAuth:             clientAuth,
	}, tunnel.QUICConfig(1)) // the control stream
	if err != nil {
		r.closeQUIC()
		return nil, fmt.Errorf("listen QUIC %s: %w", cfg.QUICAddr, err)
	}
	visitors := net.ListenConfig{Control: limitUnsent}
	visitors.SetMultipathTCP(false) // its connections do not inherit limitUnsent's option
	if r.tcp, err = visitors.Listen(context.Background(), "tcp", cfg.TLSAddr); err != nil {
		r.closeQUIC()
		return nil, fmt.Errorf("listen TLS %s: %w", cfg.TLSAddr, err)
	}
	if cfg.HTTPAddr != "" {
		if r.http, err = visitors.Listen(context.Background(), "tcp", cfg.HTTPAddr); err != nil {
			r.closeQUIC()
			_ = r.tcp.Close()
			return nil, fmt.Errorf("listen HTTP %s: %w", cfg.HTTPAddr, err)
		}
		r.httpServer = &http.Server{
			Handler:           http.HandlerFunc(r.redirect),
			ReadHeaderTimeout: 5 * time.Second,
			WriteTimeout:      5 * time.Second,
			IdleTimeout:       5 * time.Second,
			MaxHeaderBytes:    4 << 10,
		}
	}
	return r, nil
}

var cgnatPrefix = netip.MustParsePrefix("100.64.0.0/10")

func localIPs() ([]netip.Addr, error) {
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		return nil, err
	}
	var out []netip.Addr
	for _, a := range addrs {
		p, err := netip.ParsePrefix(a.String())
		if err != nil {
			continue
		}
		ip := p.Addr().Unmap()
		if !ip.IsGlobalUnicast() || ip.IsPrivate() || cgnatPrefix.Contains(ip) {
			continue
		}
		out = append(out, ip)
	}
	return out, nil
}

// checksNames is whether homes need certificates, DNS and CAA for their names.
func (r *Relay) checksNames() bool { return len(r.cfg.AllowSuffixes) > 0 }

func (r *Relay) TLSAddr() string  { return r.tcp.Addr().String() }
func (r *Relay) QUICAddr() string { return r.quic.Addr().String() }
func (r *Relay) HTTPAddr() string {
	if r.http == nil {
		return ""
	}
	return r.http.Addr().String()
}

// HasRoute reports whether a visitor for host would be forwarded to a home.
func (r *Relay) HasRoute(host string) bool {
	reg, _ := r.lookup(host)
	return reg != nil
}

// Run serves until ctx ends, then closes every listener and tunnel.
func (r *Relay) Run(ctx context.Context) error {
	names := "any name"
	if r.checksNames() {
		names = "names under " + strings.Join(r.cfg.AllowSuffixes, ", ")
	}
	r.log.Printf("relay listening: tls=%s quic=%s http=%s; homes with the key may register %s", r.TLSAddr(), r.QUICAddr(), r.HTTPAddr(), names)
	r.spawn(func() { r.acceptTunnels(ctx) })
	r.spawn(func() { r.acceptVisitors(ctx) })
	r.spawn(func() { r.reap(ctx) })
	if r.httpServer != nil {
		r.spawn(func() {
			l := &httpLimitListener{
				Listener: r.http,
				relay:    r,
				slots:    make(chan struct{}, min(r.cfg.MaxConns, 128)),
			}
			if err := r.httpServer.Serve(l); err != nil && !errors.Is(err, http.ErrServerClosed) {
				r.log.Printf("HTTP redirects: %v", err)
			}
		})
	}
	if r.cfg.StatsInterval > 0 {
		r.spawn(func() { r.logStats(ctx) })
	}

	<-ctx.Done()
	if r.httpServer != nil {
		_ = r.httpServer.Close()
	}
	_ = r.tcp.Close()
	r.mu.RLock()
	for reg := range r.regs {
		_ = reg.conn.CloseWithError(0, "relay shutting down")
	}
	r.mu.RUnlock()
	r.closeQUIC()
	r.wg.Wait()
	return nil
}

// closeQUIC frees the UDP port at once; closing only the listener leaves it
// bound until every connection has gone.
func (r *Relay) closeQUIC() {
	if r.quic != nil {
		_ = r.quic.Close()
	}
	_ = r.transport.Close()
	_ = r.transport.Conn.Close()
}

func (r *Relay) spawn(f func()) {
	r.wg.Add(1)
	go func() {
		defer r.wg.Done()
		f()
	}()
}

func (r *Relay) logStats(ctx context.Context) {
	t := time.NewTicker(r.cfg.StatsInterval)
	defer t.Stop()
	var prev [6]int64
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		s := &r.stats
		cur := [6]int64{s.total.Load(), s.refused.Load(), s.filtered.Load(), s.bytesIn.Load(), s.bytesOut.Load(), s.active.Load()}
		if cur == prev {
			continue
		}
		r.log.Printf("stats: active=%d total_conns=%d (+%d) refused=%d (+%d) filtered=%d (+%d) in=%d (+%d) out=%d (+%d)",
			cur[5], cur[0], cur[0]-prev[0], cur[1], cur[1]-prev[1], cur[2], cur[2]-prev[2], cur[3], cur[3]-prev[3], cur[4], cur[4]-prev[4])
		prev = cur
	}
}

func (r *Relay) redirect(w http.ResponseWriter, req *http.Request) {
	host := req.Host
	if h, _, err := net.SplitHostPort(host); err == nil {
		host = h
	}
	host = sni.Normalize(host)
	if !sni.ValidHostname(host) {
		http.Error(w, "bad host", http.StatusBadRequest)
		return
	}
	if r.checksNames() && !allowed(host, r.cfg.AllowSuffixes) || !r.checksNames() && !r.HasRoute(host) {
		http.NotFound(w, req)
		return
	}
	uri := req.URL.RequestURI()
	if !strings.HasPrefix(uri, "/") {
		http.Error(w, "bad request URI", http.StatusBadRequest)
		return
	}
	http.Redirect(w, req, "https://"+host+uri, http.StatusMovedPermanently)
}

func (r *Relay) acceptVisitors(ctx context.Context) {
	for {
		conn, err := r.tcp.Accept()
		if err != nil {
			if ctx.Err() != nil || errors.Is(err, net.ErrClosed) {
				return
			}
			r.log.Printf("TLS accept: %v", err)
			time.Sleep(time.Second) // out of files or memory: let some visitors leave
			continue
		}
		from := visitorKey(conn.RemoteAddr().(*net.TCPAddr).AddrPort().Addr())
		usage := r.admit(from)
		if usage == nil {
			r.stats.refused.Add(1)
			r.verbosef("dropping %s: -max-conns-per-address reached", conn.RemoteAddr())
			drop(conn)
			continue
		}
		if !r.startPeek(usage) {
			r.leave(from)
			r.stats.refused.Add(1)
			r.verbosef("dropping %s: too many connections have not sent a ClientHello", conn.RemoteAddr())
			drop(conn)
			continue
		}
		r.spawn(func() {
			defer r.leave(from)
			r.handleVisitor(ctx, conn, usage)
		})
	}
}

// drop resets c, which leaves nothing behind in the kernel for a flood to fill.
func drop(c net.Conn) {
	if tc, ok := c.(*net.TCPConn); ok {
		_ = tc.SetLinger(0)
	}
	_ = c.Close()
}

// visitorKey is what one visitor can be told apart by: an IPv6 host can pick
// any address in its /64.
func visitorKey(a netip.Addr) netip.Prefix {
	a = a.Unmap()
	bits := a.BitLen()
	if a.Is6() {
		bits = 64
	}
	p, _ := a.Prefix(bits)
	return p
}

func (r *Relay) admit(from netip.Prefix) *addressUsage {
	r.visitorsMu.Lock()
	defer r.visitorsMu.Unlock()
	u := r.byAddress[from]
	if u == nil {
		u = &addressUsage{mbps: r.cfg.MbpsPerAddr}
		r.byAddress[from] = u
	}
	if u.connections >= r.cfg.MaxConnsPerAddr {
		return nil
	}
	u.connections++
	return u
}

func (r *Relay) leave(from netip.Prefix) {
	r.visitorsMu.Lock()
	defer r.visitorsMu.Unlock()
	u := r.byAddress[from]
	u.connections--
	if u.connections == 0 && u.replenished(time.Now()) {
		delete(r.byAddress, from)
	}
}

func (r *Relay) startPeek(u *addressUsage) bool {
	r.visitorsMu.Lock()
	defer r.visitorsMu.Unlock()
	if r.peeking >= maxPeeking || u.peeking >= maxPeekingPerAddr {
		return false
	}
	r.peeking++
	u.peeking++
	return true
}

func (r *Relay) endPeek(u *addressUsage) {
	r.visitorsMu.Lock()
	defer r.visitorsMu.Unlock()
	r.peeking--
	u.peeking--
}

func (r *Relay) verbosef(format string, args ...any) {
	if r.cfg.Verbose {
		r.log.Printf(format, args...)
	}
}

// handleVisitor serves conn, which holds a place from startPeek.
func (r *Relay) handleVisitor(ctx context.Context, conn net.Conn, usage *addressUsage) {
	refuse := func(format string, args ...any) {
		r.stats.refused.Add(1)
		r.verbosef("visitor %s: "+format, append([]any{conn.RemoteAddr()}, args...)...)
		drop(conn)
	}
	_ = conn.SetReadDeadline(time.Now().Add(r.cfg.SNITimeout))
	host, hello, err := sni.Peek(conn, sni.MaxRecordLen)
	_ = conn.SetReadDeadline(time.Time{})
	r.endPeek(usage)
	if err != nil {
		refuse("%v", err)
		return
	}
	reg, a := r.lookup(host)
	if reg == nil {
		refuse("no home for %q", host)
		return
	}
	src := conn.RemoteAddr().(*net.TCPAddr).AddrPort()
	dst := conn.LocalAddr().(*net.TCPAddr).AddrPort()
	allowed := func(a *applied) bool {
		if f := a.match(src.Addr().Unmap(), host, time.Now()); f != nil {
			f.dropped.Add(1)
			r.stats.filtered.Add(1)
			drop(conn)
			return false
		}
		return true
	}
	if !allowed(a) {
		return
	}
	select {
	case r.slots <- struct{}{}:
		defer func() { <-r.slots }()
	default:
		refuse("-max-conns reached")
		return
	}
	header, err := proxyproto.Encode(src, dst)
	if err != nil {
		refuse("%v", err)
		return
	}

	v := &visitor{addr: src, host: host, reg: reg, conn: conn, usage: usage, stats: &r.stats, start: time.Now()}
	v.Writing(ctx, true, len(hello))
	stillAllowed := func() bool {
		if ctx.Err() != nil {
			_ = conn.Close()
			return false
		}
		current, rules := r.lookup(host)
		if current != reg {
			refuse("home changed for %q", host)
			return false
		}
		return rules == a || allowed(rules)
	}
	if usage.mbps > 0 && !stillAllowed() {
		return
	}
	openCtx, cancel := context.WithTimeout(ctx, streamOpenWait)
	stream, err := reg.conn.OpenStreamSync(openCtx)
	cancel()
	if err != nil {
		refuse("open stream to %s: %v", host, err)
		return
	}
	home := tunnel.NewStreamConn(stream, nil, nil)
	if !stillAllowed() {
		_ = home.Close()
		return
	}
	_ = stream.SetWriteDeadline(time.Now().Add(streamOpenWait))
	_, err = stream.Write(append(header, hello...))
	_ = stream.SetWriteDeadline(time.Time{})
	if err != nil {
		_ = home.Close()
		refuse("write to %s: %v", host, err)
		return
	}

	v.home = home
	ctx, v.cancel = context.WithCancel(ctx)
	defer v.cancel()
	v.Written(true, len(hello))
	reg.connections.Add(1)
	reg.active.Add(1)
	r.stats.total.Add(1)
	r.stats.active.Add(1)
	r.visitorsMu.Lock()
	r.visitors[v] = true
	r.visitorsMu.Unlock()
	r.verbosef("visitor %s -> %s connected", src, host)
	tunnel.Pipe(ctx, conn, home, v)
	r.untrack(v)
	reg.active.Add(-1)
	r.stats.active.Add(-1)
	r.verbosef("visitor %s -> %s disconnected in=%d out=%d dur=%s", src, host, v.toHome.bytes.Load(), v.toVisitor.bytes.Load(), time.Since(v.start).Round(time.Millisecond))
}

type httpLimitListener struct {
	net.Listener
	relay *Relay
	slots chan struct{}
}

func (l *httpLimitListener) Accept() (net.Conn, error) {
	for {
		c, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		var from netip.Prefix
		if ta, ok := c.RemoteAddr().(*net.TCPAddr); ok {
			from = visitorKey(ta.AddrPort().Addr())
		}
		if from.IsValid() && l.relay.admit(from) == nil {
			l.relay.stats.refused.Add(1)
			drop(c)
			continue
		}
		select {
		case l.slots <- struct{}{}:
			return &trackedConn{Conn: c, release: func() {
				if from.IsValid() {
					l.relay.leave(from)
				}
				<-l.slots
			}}, nil
		default:
			if from.IsValid() {
				l.relay.leave(from)
			}
			l.relay.stats.refused.Add(1)
			drop(c)
		}
	}
}

type trackedConn struct {
	net.Conn
	once    sync.Once
	release func()
}

func (c *trackedConn) Close() error {
	err := c.Conn.Close()
	c.once.Do(c.release)
	return err
}
