package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/quic-go/quic-go"
)

const (
	defaultIdleTimeout   = 2 * time.Minute
	defaultStatsInterval = 10 * time.Minute
	quicKeepAlive        = 10 * time.Second
	quicMaxIdle          = 30 * time.Second
	dnsVerifyTimeout     = 3 * time.Second
)

type RelayConfig struct {
	TLSAddr       string
	QUICAddr      string
	HTTPAddr      string
	CertPath      string
	KeyPath       string
	RootsPath     string
	Roots         *x509.CertPool
	AllowSuffixes []string
	VerifyDNS     bool
	PublicIPs     []netip.Addr
	LookupIP      func(context.Context, string) ([]netip.Addr, error)
	SNITimeout    time.Duration
	IdleTimeout   time.Duration
	StatsInterval time.Duration
	MaxConns      int
	Logger        *log.Logger
}

type trafficStats struct {
	bytesIn      atomic.Int64
	bytesOut     atomic.Int64
	totalConns   atomic.Int64
	activeConns  atomic.Int64
	refusedConns atomic.Int64
}

type tunnel struct {
	conn  *quic.Conn
	names []string
}

type Relay struct {
	tcpListener   net.Listener
	quicListener  *quic.Listener
	httpListener  net.Listener
	httpServer    *http.Server
	roots         *x509.CertPool
	allowSuffixes []string
	verifyDNS     bool
	publicIPs     map[netip.Addr]struct{}
	lookupIP      func(context.Context, string) ([]netip.Addr, error)
	pin           string
	sniTimeout    time.Duration
	idleTimeout   time.Duration
	statsInterval time.Duration
	stats         trafficStats
	slots         chan struct{}
	log           *log.Logger

	mu      sync.RWMutex
	routes  map[string][]*tunnel
	tunnels map[*tunnel]struct{}
	rr      atomic.Uint64
	wg      sync.WaitGroup
}

func NewRelay(cfg RelayConfig) (*Relay, error) {
	if cfg.TLSAddr == "" {
		cfg.TLSAddr = ":443"
	}
	if cfg.QUICAddr == "" {
		cfg.QUICAddr = ":4443"
	}
	if cfg.SNITimeout < 0 {
		return nil, errors.New("sni-timeout must not be negative")
	}
	if cfg.SNITimeout == 0 {
		cfg.SNITimeout = 5 * time.Second
	}
	if cfg.IdleTimeout < 0 {
		return nil, errors.New("idle timeout must not be negative")
	}
	if cfg.StatsInterval < 0 {
		return nil, errors.New("stats-interval must not be negative")
	}
	if cfg.MaxConns < 0 {
		return nil, errors.New("max-conns must not be negative")
	}
	if cfg.MaxConns == 0 {
		cfg.MaxConns = 1024
	}
	if cfg.Logger == nil {
		cfg.Logger = log.Default()
	}

	roots := cfg.Roots
	if roots == nil && cfg.RootsPath != "" {
		var err error
		roots, err = loadRoots(cfg.RootsPath)
		if err != nil {
			return nil, err
		}
	}

	allowSuffixes, err := parseAllowedSuffixes(cfg.AllowSuffixes)
	if err != nil {
		return nil, err
	}

	var publicIPSet map[netip.Addr]struct{}
	lookupIP := cfg.LookupIP
	if cfg.VerifyDNS {
		ips := cfg.PublicIPs
		if len(ips) == 0 {
			ips, err = detectLocalIPs()
			if err != nil {
				return nil, fmt.Errorf("detect public IPs: %w", err)
			}
		}
		publicIPSet = make(map[netip.Addr]struct{}, len(ips))
		for _, ip := range ips {
			ip = ip.Unmap()
			if !ip.IsValid() {
				return nil, fmt.Errorf("invalid public IP %q", ip)
			}
			publicIPSet[ip] = struct{}{}
		}
		if len(publicIPSet) == 0 {
			return nil, errors.New("verify-dns enabled but no non-loopback public IPs detected; pass -public-ip")
		}
		if lookupIP == nil {
			lookupIP = func(ctx context.Context, host string) ([]netip.Addr, error) {
				return net.DefaultResolver.LookupNetIP(ctx, "ip", host)
			}
		}
	}

	relayCert, pin, err := loadOrGenerateRelayCert(cfg.CertPath, cfg.KeyPath)
	if err != nil {
		return nil, fmt.Errorf("relay certificate: %w", err)
	}

	quicTLS := &tls.Config{
		MinVersion:             tls.VersionTLS13,
		SessionTicketsDisabled: true,
		Certificates:           []tls.Certificate{relayCert},
		NextProtos:             []string{alpn},
		ClientAuth:             tls.RequireAnyClientCert,
		VerifyPeerCertificate: func(rawCerts [][]byte, _ [][]*x509.Certificate) error {
			_, _, err := verifyServerCert(rawCerts, roots, allowSuffixes)
			return err
		},
	}
	quicConf := &quic.Config{
		KeepAlivePeriod:       quicKeepAlive,
		MaxIdleTimeout:        quicMaxIdle,
		MaxIncomingStreams:    -1,
		MaxIncomingUniStreams: -1,
	}

	ql, err := quic.ListenAddr(cfg.QUICAddr, quicTLS, quicConf)
	if err != nil {
		return nil, fmt.Errorf("listen quic %s: %w", cfg.QUICAddr, err)
	}

	tl, err := net.Listen("tcp", cfg.TLSAddr)
	if err != nil {
		_ = ql.Close()
		return nil, fmt.Errorf("listen tls %s: %w", cfg.TLSAddr, err)
	}

	var hl net.Listener
	if cfg.HTTPAddr != "" {
		hl, err = net.Listen("tcp", cfg.HTTPAddr)
		if err != nil {
			_ = tl.Close()
			_ = ql.Close()
			return nil, fmt.Errorf("listen http %s: %w", cfg.HTTPAddr, err)
		}
	}

	r := &Relay{
		tcpListener:   tl,
		quicListener:  ql,
		httpListener:  hl,
		roots:         roots,
		allowSuffixes: allowSuffixes,
		verifyDNS:     cfg.VerifyDNS,
		publicIPs:     publicIPSet,
		lookupIP:      lookupIP,
		pin:           pin,
		sniTimeout:    cfg.SNITimeout,
		idleTimeout:   cfg.IdleTimeout,
		statsInterval: cfg.StatsInterval,
		slots:         make(chan struct{}, cfg.MaxConns),
		log:           cfg.Logger,
		routes:        make(map[string][]*tunnel),
		tunnels:       make(map[*tunnel]struct{}),
	}
	if hl != nil {
		r.httpServer = &http.Server{
			Handler:           http.HandlerFunc(r.handleHTTPRedirect),
			ReadHeaderTimeout: 5 * time.Second,
			WriteTimeout:      5 * time.Second,
			IdleTimeout:       5 * time.Second,
		}
	}
	return r, nil
}

func detectLocalIPs() ([]netip.Addr, error) {
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		return nil, err
	}
	var out []netip.Addr
	for _, a := range addrs {
		var ip net.IP
		switch v := a.(type) {
		case *net.IPNet:
			ip = v.IP
		case *net.IPAddr:
			ip = v.IP
		}
		if ip == nil {
			continue
		}
		addr, ok := netip.AddrFromSlice(ip)
		if !ok {
			continue
		}
		addr = addr.Unmap()
		if addr.IsLoopback() || addr.IsLinkLocalUnicast() || addr.IsLinkLocalMulticast() || addr.IsMulticast() || addr.IsUnspecified() {
			continue
		}
		out = append(out, addr)
	}
	return out, nil
}

func parseIPList(raw string) ([]netip.Addr, error) {
	if strings.TrimSpace(raw) == "" {
		return nil, nil
	}
	var out []netip.Addr
	for _, part := range strings.Split(raw, ",") {
		s := strings.TrimSpace(part)
		if s == "" {
			continue
		}
		addr, err := netip.ParseAddr(s)
		if err != nil {
			return nil, fmt.Errorf("invalid IP %q: %w", s, err)
		}
		out = append(out, addr.Unmap())
	}
	return out, nil
}

func (r *Relay) TLSAddr() string  { return r.tcpListener.Addr().String() }
func (r *Relay) QUICAddr() string { return r.quicListener.Addr().String() }
func (r *Relay) HTTPAddr() string {
	if r.httpListener == nil {
		return ""
	}
	return r.httpListener.Addr().String()
}
func (r *Relay) Pin() string { return r.pin }

func (r *Relay) HasRoute(host string) bool {
	return r.lookup(host) != nil
}

func (r *Relay) Run(ctx context.Context) error {
	if r.httpListener != nil {
		r.log.Printf("relay listening: tls=%s quic=%s http=%s pin=sha256:%s", r.TLSAddr(), r.QUICAddr(), r.HTTPAddr(), r.pin)
	} else {
		r.log.Printf("relay listening: tls=%s quic=%s pin=sha256:%s", r.TLSAddr(), r.QUICAddr(), r.pin)
	}

	r.wg.Add(2)
	go func() {
		defer r.wg.Done()
		r.acceptTunnels(ctx)
	}()
	go func() {
		defer r.wg.Done()
		r.acceptClients(ctx)
	}()
	if r.httpServer != nil {
		r.wg.Add(1)
		go func() {
			defer r.wg.Done()
			if err := r.httpServer.Serve(r.httpListener); err != nil && !errors.Is(err, http.ErrServerClosed) {
				r.log.Printf("http redirect server: %v", err)
			}
		}()
	}
	if r.statsInterval > 0 {
		r.wg.Add(1)
		go func() {
			defer r.wg.Done()
			r.runStats(ctx)
		}()
	}

	<-ctx.Done()
	if r.httpServer != nil {
		_ = r.httpServer.Close()
	}
	_ = r.tcpListener.Close()
	_ = r.quicListener.Close()
	r.closeAllTunnels()
	r.wg.Wait()
	return nil
}

func (r *Relay) runStats(ctx context.Context) {
	ticker := time.NewTicker(r.statsInterval)
	defer ticker.Stop()

	var prevIn, prevOut, prevConns, prevRefused int64
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			in := r.stats.bytesIn.Load()
			out := r.stats.bytesOut.Load()
			conns := r.stats.totalConns.Load()
			active := r.stats.activeConns.Load()
			refused := r.stats.refusedConns.Load()
			r.log.Printf("stats: active=%d total_conns=%d (+%d) refused=%d (+%d) in=%d (+%d) out=%d (+%d)",
				active, conns, conns-prevConns, refused, refused-prevRefused, in, in-prevIn, out, out-prevOut)
			prevIn, prevOut, prevConns, prevRefused = in, out, conns, refused
		}
	}
}

func (r *Relay) handleHTTPRedirect(w http.ResponseWriter, req *http.Request) {
	host := req.Host
	if h, _, err := net.SplitHostPort(host); err == nil {
		host = h
	}
	host = strings.TrimSuffix(strings.ToLower(host), ".")
	if !validHostname(host) {
		http.Error(w, "bad host", http.StatusBadRequest)
		return
	}
	if len(r.allowSuffixes) > 0 {
		if !hostAllowed(host, r.allowSuffixes) {
			http.NotFound(w, req)
			return
		}
	} else if !r.HasRoute(host) {
		http.NotFound(w, req)
		return
	}
	uri := req.URL.RequestURI()
	if !strings.HasPrefix(uri, "/") {
		http.Error(w, "bad request uri", http.StatusBadRequest)
		return
	}
	target := "https://" + host + uri
	http.Redirect(w, req, target, http.StatusMovedPermanently)
}

func (r *Relay) closeAllTunnels() {
	r.mu.Lock()
	conns := make([]*quic.Conn, 0, len(r.tunnels))
	for t := range r.tunnels {
		conns = append(conns, t.conn)
	}
	r.mu.Unlock()
	for _, c := range conns {
		_ = c.CloseWithError(0, "relay shutting down")
	}
}

func (r *Relay) acceptTunnels(ctx context.Context) {
	for {
		conn, err := r.quicListener.Accept(ctx)
		if err != nil {
			if ctx.Err() != nil || errors.Is(err, quic.ErrServerClosed) {
				return
			}
			r.log.Printf("quic accept: %v", err)
			continue
		}
		r.wg.Add(1)
		go func() {
			defer r.wg.Done()
			r.handleTunnel(ctx, conn)
		}()
	}
}

func (r *Relay) handleTunnel(ctx context.Context, conn *quic.Conn) {
	certs := conn.ConnectionState().TLS.PeerCertificates
	if len(certs) == 0 {
		_ = conn.CloseWithError(1, "missing certificate")
		return
	}
	rawCerts := make([][]byte, len(certs))
	for i, c := range certs {
		rawCerts[i] = c.Raw
	}
	names, expiry, err := verifyServerCert(rawCerts, r.roots, r.allowSuffixes)
	if err != nil {
		_ = conn.CloseWithError(1, "certificate verification failed")
		return
	}

	if r.verifyDNS {
		agentIP := remoteIPString(conn.RemoteAddr())
		verified := make([]string, 0, len(names))
		for _, name := range names {
			if r.verifyDomainDNS(ctx, name) {
				verified = append(verified, name)
			} else {
				r.log.Printf("a client at %s representing %s was refused because the dns entries for %s do not point to this host", agentIP, name, name)
			}
		}
		names = verified
		if len(names) == 0 {
			_ = conn.CloseWithError(1, "DNS ownership verification failed")
			return
		}
	}

	var expiryC <-chan time.Time
	if !expiry.IsZero() {
		until := time.Until(expiry)
		if until <= 0 {
			_ = conn.CloseWithError(1, "certificate expired")
			return
		}
		expiryTimer := time.NewTimer(until)
		defer expiryTimer.Stop()
		expiryC = expiryTimer.C
	}

	t := &tunnel{conn: conn, names: names}
	r.register(t)
	r.log.Printf("agent connected %s claiming %s", conn.RemoteAddr(), strings.Join(names, ", "))

	select {
	case <-conn.Context().Done():
	case <-expiryC:
		r.log.Printf("agent certificate expired %s (%s)", conn.RemoteAddr(), strings.Join(names, ", "))
		_ = conn.CloseWithError(1, "certificate expired")
	case <-ctx.Done():
		_ = conn.CloseWithError(0, "relay shutting down")
	}

	r.unregister(t)
	r.log.Printf("agent disconnected %s (%s)", conn.RemoteAddr(), strings.Join(names, ", "))
}

func (r *Relay) verifyDomainDNS(ctx context.Context, name string) bool {
	dnsCtx, cancel := context.WithTimeout(ctx, dnsVerifyTimeout)
	defer cancel()

	var candidates []string
	if strings.HasPrefix(name, "*.") {
		base := name[2:]
		candidates = []string{"_bouncer-check." + base, base}
	} else {
		candidates = []string{name}
	}
	for _, host := range candidates {
		addrs, err := r.lookupIP(dnsCtx, host)
		if err != nil {
			continue
		}
		for _, addr := range addrs {
			if _, ok := r.publicIPs[addr.Unmap()]; ok {
				return true
			}
		}
	}
	return false
}

func (r *Relay) register(t *tunnel) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.tunnels[t] = struct{}{}
	for _, name := range t.names {
		r.routes[name] = append(r.routes[name], t)
	}
}

func (r *Relay) unregister(t *tunnel) {
	r.mu.Lock()
	defer r.mu.Unlock()
	delete(r.tunnels, t)
	for _, name := range t.names {
		list := r.routes[name]
		idx := slices.Index(list, t)
		if idx < 0 {
			continue
		}
		list = slices.Delete(list, idx, idx+1)
		if len(list) == 0 {
			delete(r.routes, name)
		} else {
			r.routes[name] = list
		}
	}
}

func (r *Relay) lookup(sni string) *tunnel {
	host := normalizeHost(sni)
	if host == "" || strings.Contains(host, "*") {
		return nil
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	if list := r.routes[host]; len(list) > 0 {
		return list[(r.rr.Add(1)-1)%uint64(len(list))]
	}
	if i := strings.IndexByte(host, '.'); i > 0 {
		if list := r.routes["*"+host[i:]]; len(list) > 0 {
			return list[(r.rr.Add(1)-1)%uint64(len(list))]
		}
	}
	return nil
}

func (r *Relay) acceptClients(ctx context.Context) {
	for {
		conn, err := r.tcpListener.Accept()
		if err != nil {
			if ctx.Err() != nil || errors.Is(err, net.ErrClosed) {
				return
			}
			r.log.Printf("tcp accept: %v", err)
			continue
		}
		select {
		case r.slots <- struct{}{}:
			r.wg.Add(1)
			go func() {
				defer r.wg.Done()
				defer func() { <-r.slots }()
				r.handleClient(ctx, conn)
			}()
		default:
			r.stats.refusedConns.Add(1)
			r.log.Printf("dropping %s: max connections reached", conn.RemoteAddr())
			_ = conn.Close()
		}
	}
}

func (r *Relay) handleClient(ctx context.Context, client net.Conn) {
	_ = client.SetReadDeadline(time.Now().Add(r.sniTimeout))
	sni, rawHello, err := peekClientHello(client, maxTLSRecordLen)
	_ = client.SetReadDeadline(time.Time{})
	if err != nil {
		r.stats.refusedConns.Add(1)
		r.log.Printf("client %s: %v", client.RemoteAddr(), err)
		_ = client.Close()
		return
	}

	t := r.lookup(sni)
	if t == nil {
		r.stats.refusedConns.Add(1)
		r.log.Printf("client %s: no agent for %q", client.RemoteAddr(), sni)
		_ = client.Close()
		return
	}

	src, err := toAddrPort(client.RemoteAddr())
	if err != nil {
		r.stats.refusedConns.Add(1)
		_ = client.Close()
		return
	}
	dst, err := toAddrPort(client.LocalAddr())
	if err != nil {
		r.stats.refusedConns.Add(1)
		_ = client.Close()
		return
	}
	proxyHdr, err := encodeProxyV2(src, dst)
	if err != nil {
		r.stats.refusedConns.Add(1)
		_ = client.Close()
		return
	}

	openCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	stream, err := t.conn.OpenStreamSync(openCtx)
	cancel()
	if err != nil {
		r.stats.refusedConns.Add(1)
		r.log.Printf("client %s -> %s: open stream: %v", src, sni, err)
		_ = client.Close()
		return
	}

	_ = stream.SetWriteDeadline(time.Now().Add(5 * time.Second))
	if _, err := stream.Write(proxyHdr); err != nil {
		r.stats.refusedConns.Add(1)
		stream.CancelWrite(0)
		stream.CancelRead(0)
		_ = client.Close()
		return
	}
	if _, err := stream.Write(rawHello); err != nil {
		r.stats.refusedConns.Add(1)
		stream.CancelWrite(0)
		stream.CancelRead(0)
		_ = client.Close()
		return
	}
	_ = stream.SetWriteDeadline(time.Time{})

	start := time.Now()
	r.stats.totalConns.Add(1)
	r.stats.activeConns.Add(1)
	defer r.stats.activeConns.Add(-1)
	helloLen := int64(len(rawHello))
	r.stats.bytesIn.Add(helloLen)
	r.log.Printf("client %s -> %s connected", src, sni)

	in, out := splice(ctx, client, stream, r.idleTimeout, &r.stats.bytesIn, &r.stats.bytesOut)
	totalIn := helloLen + in
	r.log.Printf("client %s -> %s disconnected in=%d out=%d dur=%s", src, sni, totalIn, out, time.Since(start).Round(time.Millisecond))
}

func toAddrPort(addr net.Addr) (netip.AddrPort, error) {
	switch a := addr.(type) {
	case *net.TCPAddr:
		return a.AddrPort(), nil
	case *net.UDPAddr:
		return a.AddrPort(), nil
	default:
		return netip.ParseAddrPort(addr.String())
	}
}

func remoteIPString(addr net.Addr) string {
	if addr == nil {
		return ""
	}
	if ap, err := toAddrPort(addr); err == nil {
		return ap.Addr().Unmap().String()
	}
	if h, _, err := net.SplitHostPort(addr.String()); err == nil {
		if ip, err := netip.ParseAddr(h); err == nil {
			return ip.Unmap().String()
		}
		return h
	}
	return addr.String()
}

func splice(ctx context.Context, tcp net.Conn, stream *quic.Stream, idle time.Duration, liveIn, liveOut *atomic.Int64) (in, out int64) {
	defer tcp.Close()
	defer stream.Close()

	start := time.Now()
	var lastActive atomic.Int64

	stopWatch := make(chan struct{})
	defer close(stopWatch)
	go func() {
		var timer *time.Timer
		var timerC <-chan time.Time
		if idle > 0 {
			timer = time.NewTimer(idle)
			defer timer.Stop()
			timerC = timer.C
		}
		for {
			select {
			case <-stopWatch:
				return
			case <-ctx.Done():
				stream.CancelRead(0)
				stream.CancelWrite(0)
				_ = tcp.Close()
				return
			case <-timerC:
				elapsed := time.Since(start) - time.Duration(lastActive.Load())
				if elapsed >= idle {
					stream.CancelRead(0)
					stream.CancelWrite(0)
					_ = tcp.Close()
					return
				}
				timer.Reset(idle - elapsed)
			}
		}
	}()

	done := make(chan struct{}, 2)

	// Each direction only tears down its own half so a write error on one side
	// (e.g. peer closed after sending its response) never discards in-flight
	// data in the opposite direction.
	go func() {
		n, err := copyWithActivity(stream, tcp, start, &lastActive, liveIn)
		in = n
		if err != nil {
			stream.CancelWrite(0)
		} else {
			_ = stream.Close()
		}
		done <- struct{}{}
	}()

	go func() {
		n, err := copyWithActivity(tcp, stream, start, &lastActive, liveOut)
		out = n
		if err != nil {
			stream.CancelRead(0)
		}
		if tc, ok := tcp.(interface{ CloseWrite() error }); ok {
			_ = tc.CloseWrite()
		}
		done <- struct{}{}
	}()

	<-done
	<-done
	return in, out
}

func copyWithActivity(dst io.Writer, src io.Reader, start time.Time, lastActive, counter *atomic.Int64) (int64, error) {
	buf := make([]byte, 32*1024)
	var total int64
	for {
		nr, rerr := src.Read(buf)
		if nr > 0 {
			lastActive.Store(int64(time.Since(start)))
			nw, werr := dst.Write(buf[:nr])
			if nw > 0 {
				total += int64(nw)
				if counter != nil {
					counter.Add(int64(nw))
				}
				lastActive.Store(int64(time.Since(start)))
			}
			if werr != nil {
				return total, werr
			}
			if nw != nr {
				return total, io.ErrShortWrite
			}
		}
		if rerr != nil {
			if rerr == io.EOF {
				return total, nil
			}
			return total, rerr
		}
	}
}
