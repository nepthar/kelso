package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"net/textproto"
	"net/url"
	"os"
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
)

type trafficStats struct {
	bytesIn      atomic.Int64
	bytesOut     atomic.Int64
	totalConns   atomic.Int64
	activeConns  atomic.Int64
	refusedConns atomic.Int64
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

func dialRelayQUIC(ctx context.Context, relayAddr string, cert tls.Certificate, relayPin string, relayRoots *x509.CertPool, insecureRelay bool) (*quic.Conn, func(), error) {
	tlsConf := &tls.Config{
		MinVersion:   tls.VersionTLS13,
		NextProtos:   []string{alpn},
		Certificates: []tls.Certificate{cert},
	}

	switch {
	case relayPin != "":
		// Pinning verifies the relay's exact SPKI hash instead of a CA chain.
		tlsConf.InsecureSkipVerify = true
		expected := []byte(relayPin)
		tlsConf.VerifyPeerCertificate = func(rawCerts [][]byte, _ [][]*x509.Certificate) error {
			if len(rawCerts) == 0 {
				return errors.New("relay presented no certificate")
			}
			leaf, err := x509.ParseCertificate(rawCerts[0])
			if err != nil {
				return fmt.Errorf("parse relay certificate: %w", err)
			}
			got := spkiPin(leaf)
			if subtle.ConstantTimeCompare([]byte(got), expected) != 1 {
				return fmt.Errorf("relay pin mismatch: got sha256:%s, want sha256:%s", got, relayPin)
			}
			return nil
		}
	case insecureRelay:
		tlsConf.InsecureSkipVerify = true
	default:
		host, _, err := net.SplitHostPort(relayAddr)
		if err != nil {
			return nil, nil, fmt.Errorf("parse relay addr %q: %w", relayAddr, err)
		}
		tlsConf.ServerName = host
		tlsConf.RootCAs = relayRoots
	}

	quicConf := &quic.Config{
		KeepAlivePeriod:       quicKeepAlive,
		MaxIdleTimeout:        quicMaxIdle,
		MaxIncomingStreams:    1024,
		MaxIncomingUniStreams: -1,
	}

	udpAddr, err := net.ResolveUDPAddr("udp", relayAddr)
	if err != nil {
		return nil, nil, fmt.Errorf("resolve relay %q: %w", relayAddr, err)
	}
	// Pick a local UDP socket matching the resolved address family so IPv6
	// relays work (quic.DialAddr binds IPv4zero).
	network := "udp4"
	if udpAddr.IP.To4() == nil {
		network = "udp6"
	}
	udpConn, err := net.ListenUDP(network, nil)
	if err != nil {
		return nil, nil, fmt.Errorf("listen %s: %w", network, err)
	}

	tr := &quic.Transport{Conn: udpConn}
	dialCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	conn, err := tr.Dial(dialCtx, udpAddr, tlsConf, quicConf)
	if err != nil {
		_ = tr.Close()
		_ = udpConn.Close()
		return nil, nil, err
	}
	cleanup := func() {
		_ = conn.CloseWithError(0, "gateway shutting down")
		_ = tr.Close()
		_ = udpConn.Close()
	}
	return conn, cleanup, nil
}

type RouteConfig struct {
	Host               string   `json:"host"`
	Upstream           string   `json:"upstream"`
	Auth               bool     `json:"auth,omitempty"`
	StripHeaders       []string `json:"strip_headers,omitempty"`
	InsecureSkipVerify bool     `json:"insecure_skip_verify,omitempty"`
}

type gatewayFileConfig struct {
	Routes      []RouteConfig `json:"routes"`
	ForwardAuth string        `json:"forward_auth,omitempty"`
	IPFilter    []string      `json:"ip_filter,omitempty"`
}

func loadGatewayConfigFile(path string) (gatewayFileConfig, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return gatewayFileConfig{}, fmt.Errorf("read config %s: %w", path, err)
	}
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 {
		return gatewayFileConfig{}, fmt.Errorf("config %s is empty", path)
	}
	var cfg gatewayFileConfig
	if trimmed[0] == '[' {
		if err := json.Unmarshal(trimmed, &cfg.Routes); err != nil {
			return gatewayFileConfig{}, fmt.Errorf("parse routes config %s: %w", path, err)
		}
		return cfg, nil
	}
	if err := json.Unmarshal(trimmed, &cfg); err != nil {
		return gatewayFileConfig{}, fmt.Errorf("parse gateway config %s: %w", path, err)
	}
	return cfg, nil
}

func parseRouteFlag(spec string) (RouteConfig, error) {
	host, upstream, ok := strings.Cut(spec, "=")
	if !ok || strings.TrimSpace(host) == "" || strings.TrimSpace(upstream) == "" {
		return RouteConfig{}, fmt.Errorf("invalid -route %q (expected host=upstream)", spec)
	}
	return RouteConfig{
		Host:     strings.TrimSpace(host),
		Upstream: strings.TrimSpace(upstream),
	}, nil
}

type GatewayConfig struct {
	RelayAddr     string
	ListenAddr    string
	ControlSocket string
	CertProvider  CertProvider
	RelayPin      string
	RelayCAPath   string
	RelayRoots    *x509.CertPool
	InsecureRelay bool
	Routes        []RouteConfig
	ForwardAuth   string
	IPFilter      *IPFilter
	IdleTimeout   time.Duration
	StatsInterval time.Duration
	Logger        *log.Logger
	Dev           bool
}

type RelayClientConfig struct {
	Addr     string
	Pin      string
	CAPath   string
	Roots    *x509.CertPool
	Insecure bool
}

type compiledRoute struct {
	cfg        RouteConfig
	target     *url.URL
	stripCanon []string
	proxy      *httputil.ReverseProxy
}

type routingState struct {
	routes      map[string]*compiledRoute
	forwardAuth string
}

type Gateway struct {
	certProvider      CertProvider
	defaultTransport  *http.Transport
	insecureTransport *http.Transport
	routing           atomic.Pointer[routingState]
	authClient        *http.Client
	ipFilter          *IPFilter
	idleTimeout       time.Duration
	statsInterval     time.Duration
	stats             trafficStats
	log               *log.Logger
	rules             atomic.Pointer[ruleSet]
	recent            recentRing
	startedAt         time.Time
	dev               bool

	relayMu        sync.Mutex
	relayCfg       RelayClientConfig
	relayCancel    context.CancelFunc
	relayRunCtx    context.Context
	relayConnected atomic.Bool

	directListener  net.Listener
	controlPath     string
	controlListener net.Listener
	controlServer   *http.Server
	chanLn          *chanListener
	httpServer      *http.Server
	wg              sync.WaitGroup
}

func NewGateway(cfg GatewayConfig) (*Gateway, error) {
	if cfg.RelayAddr == "" && cfg.ListenAddr == "" && cfg.ControlSocket == "" {
		return nil, errors.New("at least one of -relay, -listen, or -control is required")
	}
	if cfg.CertProvider == nil {
		return nil, errors.New("certificate provider is required")
	}
	if cfg.IdleTimeout < 0 {
		return nil, errors.New("idle timeout must not be negative")
	}
	if cfg.StatsInterval < 0 {
		return nil, errors.New("stats-interval must not be negative")
	}
	if cfg.Logger == nil {
		cfg.Logger = log.Default()
	}

	relayCfg, err := validateRelayClientConfig(RelayClientConfig{
		Addr:     cfg.RelayAddr,
		Pin:      cfg.RelayPin,
		CAPath:   cfg.RelayCAPath,
		Roots:    cfg.RelayRoots,
		Insecure: cfg.InsecureRelay,
	})
	if err != nil {
		return nil, err
	}

	defaultTransport := &http.Transport{
		Proxy:                 http.ProxyFromEnvironment,
		DialContext:           (&net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          100,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ExpectContinueTimeout: time.Second,
	}
	insecureTransport := defaultTransport.Clone()
	insecureTransport.TLSClientConfig = &tls.Config{InsecureSkipVerify: true}

	ipFilter := cfg.IPFilter
	if ipFilter == nil {
		ipFilter, _ = NewIPFilter(nil)
	}

	var directLn net.Listener
	if cfg.ListenAddr != "" {
		directLn, err = net.Listen("tcp", cfg.ListenAddr)
		if err != nil {
			return nil, fmt.Errorf("listen %s: %w", cfg.ListenAddr, err)
		}
	}

	var controlLn net.Listener
	if cfg.ControlSocket != "" {
		controlLn, err = listenControlSocket(cfg.ControlSocket)
		if err != nil {
			if directLn != nil {
				_ = directLn.Close()
			}
			return nil, err
		}
	}

	var lnAddr net.Addr = dummyAddr("bouncer-gateway")
	if directLn != nil {
		lnAddr = directLn.Addr()
	}

	g := &Gateway{
		certProvider:      cfg.CertProvider,
		defaultTransport:  defaultTransport,
		insecureTransport: insecureTransport,
		authClient:        &http.Client{Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
		ipFilter:          ipFilter,
		idleTimeout:       cfg.IdleTimeout,
		statsInterval:     cfg.StatsInterval,
		log:               cfg.Logger,
		relayCfg:          relayCfg,
		directListener:    directLn,
		controlPath:       cfg.ControlSocket,
		controlListener:   controlLn,
		chanLn:            newChanListener(lnAddr),
		startedAt:         time.Now(),
		dev:               cfg.Dev,
	}
	g.rules.Store(&ruleSet{})

	if _, err := g.SetRoutes(cfg.Routes, cfg.ForwardAuth); err != nil {
		if directLn != nil {
			_ = directLn.Close()
		}
		if controlLn != nil {
			_ = controlLn.Close()
			_ = os.Remove(cfg.ControlSocket)
		}
		return nil, err
	}

	g.httpServer = &http.Server{
		Handler:           g,
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       cfg.IdleTimeout,
		ConnContext: func(ctx context.Context, c net.Conn) context.Context {
			return contextWithPolicy(ctx, extractPolicyAction(c))
		},
	}
	if controlLn != nil {
		g.controlServer = &http.Server{
			Handler:           g.controlHandler(),
			ReadHeaderTimeout: 5 * time.Second,
			WriteTimeout:      maxRecentWait + 15*time.Second,
			IdleTimeout:       60 * time.Second,
		}
	}
	return g, nil
}

func validateRelayClientConfig(cfg RelayClientConfig) (RelayClientConfig, error) {
	if cfg.Addr == "" {
		return RelayClientConfig{}, nil
	}
	if err := validateRelayTLSFlags(cfg.Pin, cfg.CAPath, cfg.Roots, cfg.Insecure); err != nil {
		return RelayClientConfig{}, err
	}
	pin, err := parsePin(cfg.Pin)
	if err != nil {
		return RelayClientConfig{}, err
	}
	roots := cfg.Roots
	if roots == nil && cfg.CAPath != "" {
		roots, err = loadRoots(cfg.CAPath)
		if err != nil {
			return RelayClientConfig{}, err
		}
	}
	return RelayClientConfig{
		Addr:     cfg.Addr,
		Pin:      pin,
		CAPath:   cfg.CAPath,
		Roots:    roots,
		Insecure: cfg.Insecure,
	}, nil
}

// SetRoutes compiles routes and forwardAuth off the hot path and atomically swaps
// the active routing table. On error, the previous routing table remains active.
func (g *Gateway) SetRoutes(routeConfigs []RouteConfig, forwardAuth string) (int, error) {
	if forwardAuth != "" {
		u, err := url.Parse(forwardAuth)
		if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
			return 0, fmt.Errorf("invalid forward_auth URL %q", forwardAuth)
		}
	}

	routes := make(map[string]*compiledRoute, len(routeConfigs))
	for _, rc := range routeConfigs {
		host := normalizeHost(rc.Host)
		if !validRouteName(host) {
			return 0, fmt.Errorf("invalid route host %q", rc.Host)
		}
		target, err := url.Parse(rc.Upstream)
		if err != nil || (target.Scheme != "http" && target.Scheme != "https") || target.Host == "" {
			return 0, fmt.Errorf("invalid upstream URL %q for host %q", rc.Upstream, rc.Host)
		}
		stripCanon := make([]string, 0, len(rc.StripHeaders))
		for _, h := range rc.StripHeaders {
			h = strings.TrimSpace(h)
			if h != "" {
				stripCanon = append(stripCanon, textproto.CanonicalMIMEHeaderKey(h))
			}
		}

		tr := g.defaultTransport
		if rc.InsecureSkipVerify {
			tr = g.insecureTransport
		}

		cr := &compiledRoute{
			cfg:        rc,
			target:     target,
			stripCanon: stripCanon,
		}
		cr.proxy = &httputil.ReverseProxy{
			Transport:     tr,
			FlushInterval: -1,
			Rewrite: func(pr *httputil.ProxyRequest) {
				pr.SetURL(cr.target)
				peerIP := peerIPFromContext(pr.In.Context())
				if peerIP == "" {
					peerIP = remoteIPFromAddrString(pr.In.RemoteAddr)
				}
				pr.Out.Header.Set("X-Real-IP", peerIP)
				pr.Out.Header.Set("X-Forwarded-For", peerIP)
				pr.Out.Header.Set("X-Forwarded-Proto", "https")
				pr.Out.Header.Set("X-Forwarded-Host", pr.In.Host)
				for _, h := range cr.stripCanon {
					pr.Out.Header.Del(h)
				}
				for k, vals := range authHeadersFromContext(pr.In.Context()) {
					pr.Out.Header[k] = append([]string(nil), vals...)
				}
			},
			ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
				g.log.Printf("upstream %s (%s): %v", cr.cfg.Upstream, r.Host, err)
				http.Error(w, "bad gateway", http.StatusBadGateway)
			},
		}
		routes[host] = cr
	}

	g.routing.Store(&routingState{
		routes:      routes,
		forwardAuth: forwardAuth,
	})
	return len(routes), nil
}

// SetRelay validates and hot-swaps the outbound QUIC relay connection. Passing an
// empty Addr disables the relay tunnel cleanly without affecting direct listeners.
func (g *Gateway) SetRelay(cfg RelayClientConfig) error {
	validated, err := validateRelayClientConfig(cfg)
	if err != nil {
		return err
	}

	g.relayMu.Lock()
	defer g.relayMu.Unlock()

	if g.relayCancel != nil {
		g.relayCancel()
		g.relayCancel = nil
	}
	g.relayCfg = validated
	if g.relayRunCtx != nil && validated.Addr != "" {
		g.startRelayLocked(g.relayRunCtx, validated)
	}
	return nil
}

func (g *Gateway) startRelayLocked(parent context.Context, cfg RelayClientConfig) {
	rctx, cancel := context.WithCancel(parent)
	g.relayCancel = cancel
	g.wg.Add(1)
	go func() {
		defer g.wg.Done()
		g.runRelayLoop(rctx, cfg)
	}()
}

func (g *Gateway) StatsSnapshot() gatewayStatsSnapshot {
	rs := g.routing.Load()
	allowN, dropN, authN := g.ipFilter.Counts()
	g.relayMu.Lock()
	relayAddr := g.relayCfg.Addr
	g.relayMu.Unlock()
	return gatewayStatsSnapshot{
		ActiveConns:  g.stats.activeConns.Load(),
		TotalConns:   g.stats.totalConns.Load(),
		RefusedConns: g.stats.refusedConns.Load(),
		Dropped:      g.ipFilter.Dropped(),
		ForcedAuth:   g.ipFilter.ForcedAuth(),
		BytesIn:      g.stats.bytesIn.Load(),
		BytesOut:     g.stats.bytesOut.Load(),
		Routes:       len(rs.routes),
		ForwardAuth:  rs.forwardAuth,
		IPLists:      ipListCounts{Allow: allowN, Drop: dropN, Auth: authN},
		Relay:        relayStatusSummary{Addr: relayAddr, Connected: g.relayConnected.Load()},
		StartedAt:    formatJSONTime(g.startedAt),
		Rules:        g.rules.Load().stats(time.Now()),
	}
}

func (g *Gateway) ListenAddr() string {
	if g.directListener == nil {
		return ""
	}
	return g.directListener.Addr().String()
}

func (g *Gateway) Run(ctx context.Context) error {
	rs := g.routing.Load()
	allowN, dropN, authN := g.ipFilter.Counts()
	g.relayMu.Lock()
	initialRelay := g.relayCfg
	g.relayRunCtx = ctx
	if initialRelay.Addr != "" {
		g.startRelayLocked(ctx, initialRelay)
	}
	g.relayMu.Unlock()

	g.log.Printf("gateway starting: relay=%q listen=%q control=%q routes=%d ip-filter=(allow=%d drop=%d auth=%d)",
		initialRelay.Addr, g.ListenAddr(), g.controlPath, len(rs.routes), allowN, dropN, authN)

	serverTLS := &tls.Config{
		MinVersion:     tls.VersionTLS12,
		GetCertificate: g.certProvider.GetCertificate,
		NextProtos:     []string{"h2", "http/1.1"},
	}
	tlsLn := tls.NewListener(g.chanLn, serverTLS)

	g.wg.Add(1)
	go func() {
		defer g.wg.Done()
		if err := g.httpServer.Serve(tlsLn); err != nil && !errors.Is(err, http.ErrServerClosed) && !errors.Is(err, net.ErrClosed) {
			g.log.Printf("https server: %v", err)
		}
	}()

	if g.controlServer != nil {
		g.wg.Add(1)
		go func() {
			defer g.wg.Done()
			if err := g.controlServer.Serve(g.controlListener); err != nil && !errors.Is(err, http.ErrServerClosed) && !errors.Is(err, net.ErrClosed) {
				g.log.Printf("control server: %v", err)
			}
		}()
	}

	if g.directListener != nil {
		g.wg.Add(1)
		go func() {
			defer g.wg.Done()
			g.acceptDirect(ctx)
		}()
	}

	if g.statsInterval > 0 {
		g.wg.Add(1)
		go func() {
			defer g.wg.Done()
			g.runStats(ctx)
		}()
	}

	<-ctx.Done()
	g.relayMu.Lock()
	if g.relayCancel != nil {
		g.relayCancel()
		g.relayCancel = nil
	}
	g.relayRunCtx = nil
	g.relayMu.Unlock()

	if g.controlServer != nil {
		_ = g.controlServer.Close()
		_ = os.Remove(g.controlPath)
	}
	if g.directListener != nil {
		_ = g.directListener.Close()
	}
	_ = g.chanLn.Close()
	_ = g.httpServer.Close()
	g.wg.Wait()
	return nil
}

func (g *Gateway) runStats(ctx context.Context) {
	ticker := time.NewTicker(g.statsInterval)
	defer ticker.Stop()

	var prevIn, prevOut, prevConns, prevRefused, prevDropped, prevAuth int64
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			in := g.stats.bytesIn.Load()
			out := g.stats.bytesOut.Load()
			conns := g.stats.totalConns.Load()
			active := g.stats.activeConns.Load()
			refused := g.stats.refusedConns.Load()
			dropped := g.ipFilter.Dropped()
			authForced := g.ipFilter.ForcedAuth()
			g.log.Printf("stats: active=%d total_conns=%d (+%d) refused=%d (+%d) dropped=%d (+%d) auth_forced=%d (+%d) in=%d (+%d) out=%d (+%d)",
				active, conns, conns-prevConns, refused, refused-prevRefused,
				dropped, dropped-prevDropped, authForced, authForced-prevAuth,
				in, in-prevIn, out, out-prevOut)
			prevIn, prevOut, prevConns, prevRefused, prevDropped, prevAuth = in, out, conns, refused, dropped, authForced
		}
	}
}

func (g *Gateway) runRelayLoop(ctx context.Context, cfg RelayClientConfig) {
	backoff := time.Second
	const maxBackoff = 30 * time.Second

	for {
		connectedFor, err := g.dialAndServeRelay(ctx, cfg)
		if ctx.Err() != nil {
			return
		}
		if connectedFor > 10*time.Second {
			backoff = time.Second
		}
		g.log.Printf("relay tunnel disconnected: %v (reconnecting in %s)", err, backoff)

		select {
		case <-ctx.Done():
			return
		case <-time.After(backoff):
		}
		backoff = min(backoff*2, maxBackoff)
	}
}

func (g *Gateway) dialAndServeRelay(ctx context.Context, cfg RelayClientConfig) (time.Duration, error) {
	clientCert, err := g.certProvider.ClientCertificate()
	if err != nil {
		return 0, fmt.Errorf("client certificate: %w", err)
	}
	conn, cleanup, err := dialRelayQUIC(ctx, cfg.Addr, clientCert, cfg.Pin, cfg.Roots, cfg.Insecure)
	if err != nil {
		return 0, err
	}
	defer cleanup()

	g.relayConnected.Store(true)
	defer g.relayConnected.Store(false)

	connectedAt := time.Now()
	g.log.Printf("connected to relay %s", cfg.Addr)

	for {
		stream, err := conn.AcceptStream(ctx)
		if err != nil {
			return time.Since(connectedAt), err
		}
		g.wg.Add(1)
		go func() {
			defer g.wg.Done()
			g.handleRelayStream(ctx, conn.LocalAddr(), stream)
		}()
	}
}

func (g *Gateway) handleRelayStream(ctx context.Context, localFallback net.Addr, stream *quic.Stream) {
	_ = stream.SetReadDeadline(time.Now().Add(5 * time.Second))
	src, dst, _, err := readProxyV2(stream)
	_ = stream.SetReadDeadline(time.Time{})
	if err != nil {
		g.stats.refusedConns.Add(1)
		g.log.Printf("relay stream %d: %v", stream.StreamID(), err)
		stream.CancelRead(0)
		stream.CancelWrite(0)
		return
	}

	action := g.ipFilter.Check(src.Addr())
	if action == ActionDrop {
		g.stats.refusedConns.Add(1)
		g.log.Printf("client %s dropped pre-TLS (relay)", src.Addr().Unmap())
		stream.CancelRead(0)
		stream.CancelWrite(0)
		return
	}

	var localAddr net.Addr = localFallback
	if dst.IsValid() {
		localAddr = net.TCPAddrFromAddrPort(dst)
	}
	rawConn := &quicStreamConn{
		stream:     stream,
		remoteAddr: net.TCPAddrFromAddrPort(src),
		localAddr:  localAddr,
	}
	wrapped := g.wrapConn(rawConn, action, "relay")
	if !g.chanLn.Enqueue(ctx, wrapped) {
		_ = wrapped.Close()
	}
}

func (g *Gateway) acceptDirect(ctx context.Context) {
	for {
		conn, err := g.directListener.Accept()
		if err != nil {
			if ctx.Err() != nil || errors.Is(err, net.ErrClosed) {
				return
			}
			g.log.Printf("direct accept: %v", err)
			continue
		}
		ap, err := toAddrPort(conn.RemoteAddr())
		if err != nil {
			g.stats.refusedConns.Add(1)
			_ = conn.Close()
			continue
		}
		action := g.ipFilter.Check(ap.Addr())
		if action == ActionDrop {
			g.stats.refusedConns.Add(1)
			g.log.Printf("client %s dropped pre-TLS (direct)", ap.Addr().Unmap())
			_ = conn.Close()
			continue
		}
		wrapped := g.wrapConn(conn, action, "direct")
		if !g.chanLn.Enqueue(ctx, wrapped) {
			_ = wrapped.Close()
		}
	}
}

func (g *Gateway) wrapConn(c net.Conn, action PolicyAction, source string) *trackedConn {
	g.stats.totalConns.Add(1)
	g.stats.activeConns.Add(1)
	g.log.Printf("client %s connected (%s)", c.RemoteAddr(), source)
	return &trackedConn{
		Conn:   c,
		action: action,
		source: source,
		start:  time.Now(),
		stats:  &g.stats,
		log:    g.log,
	}
}

func (rs *routingState) lookup(hostHeader string) *compiledRoute {
	if rs == nil {
		return nil
	}
	host := hostHeader
	if h, _, err := net.SplitHostPort(host); err == nil {
		host = h
	}
	host = normalizeHost(host)
	if host == "" || strings.Contains(host, "*") {
		return nil
	}
	if r, ok := rs.routes[host]; ok {
		return r
	}
	if i := strings.IndexByte(host, '.'); i > 0 {
		if r, ok := rs.routes["*"+host[i:]]; ok {
			return r
		}
	}
	return nil
}

func (g *Gateway) ServeHTTP(w http.ResponseWriter, req *http.Request) {
	start := time.Now()
	view := viewOfRequest(req)
	sw := &statusWriter{ResponseWriter: w}
	decide, shadow := g.serve(sw, req, &view, start)
	if decide != nil && decide.action == ruleClose {
		g.recent.add(newRecentEntry(&view, start, 0, time.Since(start), decide, shadow))
		closeWithoutResponse(w, req)
		return
	}
	g.recent.add(newRecentEntry(&view, start, sw.status, time.Since(start), decide, shadow))
}

// serve answers req unless a close rule decides; the caller does the closing.
func (g *Gateway) serve(w *statusWriter, req *http.Request, view *reqView, now time.Time) (decide, shadow *compiledRule) {
	// Re-evaluate live IP policy and Layer-7 rules before route lookup so
	// scanners hitting unrouted hosts are still governed (matching rules_test).
	policy := policyFromContext(req.Context())
	if view.ip.IsValid() {
		policy = g.ipFilter.Lookup(view.ip)
	}
	if policy == ActionDrop {
		http.Error(w, "forbidden", http.StatusForbidden)
		return nil, nil
	}

	if !g.ipFilter.Allowlisted(view.ip) {
		decide, shadow = g.rules.Load().evaluate(view, now)
	}
	forceAuth := false
	if decide != nil {
		switch decide.action {
		case ruleDrop:
			http.Error(w, "forbidden", http.StatusForbidden)
			return decide, shadow
		case ruleClose:
			return decide, shadow
		case ruleAuth:
			forceAuth = true
		}
	}

	rs := g.routing.Load()
	route := rs.lookup(req.Host)
	if route == nil {
		http.NotFound(w, req)
		return decide, shadow
	}

	peerIP := remoteIPFromAddrString(req.RemoteAddr)
	for _, h := range route.stripCanon {
		req.Header.Del(h)
	}

	var authHeaders http.Header
	if route.cfg.Auth || policy == ActionAuth || forceAuth {
		if rs.forwardAuth == "" {
			http.Error(w, "forbidden", http.StatusForbidden)
			return decide, shadow
		}
		var ok bool
		authHeaders, ok = g.runForwardAuth(w, req, peerIP, route, rs.forwardAuth)
		if !ok {
			return decide, shadow
		}
	}

	ctx := contextWithProxyMeta(req.Context(), peerIP, authHeaders)
	route.proxy.ServeHTTP(w, req.WithContext(ctx))
	return decide, shadow
}

// closeWithoutResponse ends the connection (HTTP/1) or stream (HTTP/2) with no reply.
func closeWithoutResponse(w http.ResponseWriter, req *http.Request) {
	if req.ProtoMajor == 1 {
		if conn, _, err := http.NewResponseController(w).Hijack(); err == nil {
			_ = conn.Close()
			return
		}
	}
	panic(http.ErrAbortHandler)
}

// statusWriter records the response status. Unwrap lets ReverseProxy reach the
// underlying writer's Flush; Hijack is here so a WebSocket upgrade records 101.
type statusWriter struct {
	http.ResponseWriter
	status int
}

func (w *statusWriter) WriteHeader(code int) {
	if w.status == 0 && (code >= 200 || code == http.StatusSwitchingProtocols) {
		w.status = code
	}
	w.ResponseWriter.WriteHeader(code)
}

func (w *statusWriter) Write(p []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return w.ResponseWriter.Write(p)
}

func (w *statusWriter) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	conn, brw, err := http.NewResponseController(w.ResponseWriter).Hijack()
	if err == nil && w.status == 0 {
		w.status = http.StatusSwitchingProtocols
	}
	return conn, brw, err
}

func (w *statusWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (g *Gateway) runForwardAuth(w http.ResponseWriter, req *http.Request, peerIP string, route *compiledRoute, forwardAuth string) (http.Header, bool) {
	authReq, err := http.NewRequestWithContext(req.Context(), http.MethodGet, forwardAuth, nil)
	if err != nil {
		g.log.Printf("forward-auth request build: %v", err)
		http.Error(w, "bad gateway", http.StatusBadGateway)
		return nil, false
	}
	authReq.Header.Set("X-Forwarded-Method", req.Method)
	authReq.Header.Set("X-Forwarded-Proto", "https")
	authReq.Header.Set("X-Forwarded-Host", req.Host)
	authReq.Header.Set("X-Forwarded-Uri", req.URL.RequestURI())
	authReq.Header.Set("X-Real-IP", peerIP)
	authReq.Header.Set("X-Forwarded-For", peerIP)
	if cookies := req.Header.Values("Cookie"); len(cookies) > 0 {
		authReq.Header["Cookie"] = append([]string(nil), cookies...)
	}
	if authz := req.Header.Values("Authorization"); len(authz) > 0 {
		authReq.Header["Authorization"] = append([]string(nil), authz...)
	}

	resp, err := g.authClient.Do(authReq)
	if err != nil {
		g.log.Printf("forward-auth %s: %v", forwardAuth, err)
		http.Error(w, "auth service unavailable", http.StatusBadGateway)
		return nil, false
	}
	defer resp.Body.Close()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		copyResponseHeaders(w.Header(), resp.Header)
		w.WriteHeader(resp.StatusCode)
		_, _ = io.Copy(w, resp.Body)
		return nil, false
	}
	_, _ = io.Copy(io.Discard, resp.Body)

	injected := make(http.Header)
	if cookies := resp.Header.Values("Cookie"); len(cookies) > 0 {
		injected["Cookie"] = append([]string(nil), cookies...)
	}
	for _, h := range route.stripCanon {
		if vals := resp.Header.Values(h); len(vals) > 0 {
			injected[h] = append([]string(nil), vals...)
		}
	}
	return injected, true
}

func copyResponseHeaders(dst, src http.Header) {
	for k, vals := range src {
		switch textproto.CanonicalMIMEHeaderKey(k) {
		case "Connection", "Keep-Alive", "Proxy-Authenticate", "Proxy-Authorization", "Te", "Trailer", "Transfer-Encoding", "Upgrade":
			continue
		}
		dst[k] = append([]string(nil), vals...)
	}
}

func remoteIPFromAddrString(addr string) string {
	if ap, err := netip.ParseAddrPort(addr); err == nil {
		return ap.Addr().Unmap().String()
	}
	if h, _, err := net.SplitHostPort(addr); err == nil {
		if ip, err := netip.ParseAddr(h); err == nil {
			return ip.Unmap().String()
		}
		return h
	}
	return addr
}

type quicStreamConn struct {
	stream     *quic.Stream
	remoteAddr net.Addr
	localAddr  net.Addr
	closeOnce  sync.Once
}

func (c *quicStreamConn) Read(p []byte) (int, error)  { return c.stream.Read(p) }
func (c *quicStreamConn) Write(p []byte) (int, error) { return c.stream.Write(p) }
func (c *quicStreamConn) Close() error {
	var err error
	c.closeOnce.Do(func() {
		c.stream.CancelRead(0)
		err = c.stream.Close()
	})
	return err
}
func (c *quicStreamConn) LocalAddr() net.Addr                { return c.localAddr }
func (c *quicStreamConn) RemoteAddr() net.Addr               { return c.remoteAddr }
func (c *quicStreamConn) SetDeadline(t time.Time) error      { return c.stream.SetDeadline(t) }
func (c *quicStreamConn) SetReadDeadline(t time.Time) error  { return c.stream.SetReadDeadline(t) }
func (c *quicStreamConn) SetWriteDeadline(t time.Time) error { return c.stream.SetWriteDeadline(t) }

type policyConn interface {
	PolicyAction() PolicyAction
}

type trackedConn struct {
	net.Conn
	action    PolicyAction
	source    string
	start     time.Time
	stats     *trafficStats
	log       *log.Logger
	in        atomic.Int64
	out       atomic.Int64
	closeOnce sync.Once
}

func (c *trackedConn) PolicyAction() PolicyAction { return c.action }

func (c *trackedConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	if n > 0 {
		c.in.Add(int64(n))
		c.stats.bytesIn.Add(int64(n))
	}
	return n, err
}

func (c *trackedConn) Write(p []byte) (int, error) {
	n, err := c.Conn.Write(p)
	if n > 0 {
		c.out.Add(int64(n))
		c.stats.bytesOut.Add(int64(n))
	}
	return n, err
}

func (c *trackedConn) Close() error {
	var err error
	c.closeOnce.Do(func() {
		err = c.Conn.Close()
		c.stats.activeConns.Add(-1)
		c.log.Printf("client %s disconnected (%s) in=%d out=%d dur=%s",
			c.RemoteAddr(), c.source, c.in.Load(), c.out.Load(), time.Since(c.start).Round(time.Millisecond))
	})
	return err
}

func extractPolicyAction(c net.Conn) PolicyAction {
	for c != nil {
		if pc, ok := c.(policyConn); ok {
			return pc.PolicyAction()
		}
		if wrapper, ok := c.(interface{ NetConn() net.Conn }); ok {
			next := wrapper.NetConn()
			if next == c {
				break
			}
			c = next
			continue
		}
		break
	}
	return ActionAllow
}

type chanListener struct {
	ch        chan net.Conn
	closed    chan struct{}
	closeOnce sync.Once
	addr      net.Addr
}

func newChanListener(addr net.Addr) *chanListener {
	return &chanListener{
		ch:     make(chan net.Conn, 128),
		closed: make(chan struct{}),
		addr:   addr,
	}
}

func (l *chanListener) Enqueue(ctx context.Context, c net.Conn) bool {
	select {
	case <-l.closed:
		return false
	case <-ctx.Done():
		return false
	case l.ch <- c:
		return true
	}
}

func (l *chanListener) Accept() (net.Conn, error) {
	select {
	case c := <-l.ch:
		return c, nil
	case <-l.closed:
		return nil, net.ErrClosed
	}
}

func (l *chanListener) Close() error {
	l.closeOnce.Do(func() {
		close(l.closed)
		for {
			select {
			case c := <-l.ch:
				_ = c.Close()
			default:
				return
			}
		}
	})
	return nil
}

func (l *chanListener) Addr() net.Addr { return l.addr }

type dummyAddr string

func (d dummyAddr) Network() string { return "bouncer" }
func (d dummyAddr) String() string  { return string(d) }

type ctxKey int

const (
	ctxKeyPolicy ctxKey = iota
	ctxKeyPeerIP
	ctxKeyAuthHeaders
)

func contextWithPolicy(ctx context.Context, action PolicyAction) context.Context {
	return context.WithValue(ctx, ctxKeyPolicy, action)
}

func policyFromContext(ctx context.Context) PolicyAction {
	if v, ok := ctx.Value(ctxKeyPolicy).(PolicyAction); ok {
		return v
	}
	return ActionAllow
}

func contextWithProxyMeta(ctx context.Context, peerIP string, headers http.Header) context.Context {
	ctx = context.WithValue(ctx, ctxKeyPeerIP, peerIP)
	if len(headers) > 0 {
		ctx = context.WithValue(ctx, ctxKeyAuthHeaders, headers)
	}
	return ctx
}

func peerIPFromContext(ctx context.Context) string {
	if v, ok := ctx.Value(ctxKeyPeerIP).(string); ok {
		return v
	}
	return ""
}

func authHeadersFromContext(ctx context.Context) http.Header {
	if v, ok := ctx.Value(ctxKeyAuthHeaders).(http.Header); ok {
		return v
	}
	return nil
}
