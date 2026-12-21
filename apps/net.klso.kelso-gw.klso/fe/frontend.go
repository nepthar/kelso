package main

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/tls"
	"encoding/hex"
	"errors"
	"io"
	"log"
	"math"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	authBodyLimit = 64 << 10
	startingPage  = "This gateway is starting. Try again in a moment."
	directPage    = "This gateway answers direct connections only from its own network.\n" +
		"Its operator can allow visitors from the internet this way with the \"Direct internet\" switch on the admin page's Settings."
	shedPage       = "This gateway is turning this address away for a minute: too many of its requests were refused."
	notPublicPage  = "This app is not open to the internet."
	lockedPage     = "This app is locked down: too many refused requests from the internet. Try again in a few minutes."
	cloudflarePage = directPage + "\n" +
		"This came through Cloudflare without a web gateway's Origin Server Name. For a Cloudflare Tunnel, set it in the tunnel's TLS settings as Settings shows under Web gateways."
)

type Frontend struct {
	linkKey      string
	controller   *url.URL
	admin        *url.URL
	certs        *certs
	instance     string
	startedAt    time.Time
	blocked      atomic.Uint64           // every request and relayed connection a rule turned away
	routing      atomic.Pointer[routing] // nil until the first config arrives
	openMu       sync.Mutex
	previousSent map[string]*atomic.Int64      // previous routing's counters, guarded by openMu
	open         map[*visit]context.CancelFunc // visitor requests in progress
	// gateways holds the addresses of the container's default gateways. Nil
	// means none could be read, and then no visitor is on the LAN.
	gateways map[netip.Addr]bool
	recent   ring
	totals   totals
	denials  denials
	tunnels  *tunnels
	auth     *http.Client
	visitors *httputil.ReverseProxy
	admins   *httputil.ReverseProxy
}

func newFrontend(linkKey string, controller, admin *url.URL, c *certs) *Frontend {
	f := &Frontend{
		linkKey:    linkKey,
		controller: controller,
		admin:      admin,
		certs:      c,
		instance:   randomID(),
		startedAt:  time.Now(),
		totals:     totals{limit: 5000},
		open:       map[*visit]context.CancelFunc{},
	}
	f.tunnels = newTunnels(c)
	upstreams := &http.Transport{
		DialContext:         (&net.Dialer{Timeout: 10 * time.Second}).DialContext,
		TLSClientConfig:     &tls.Config{InsecureSkipVerify: true},
		TLSNextProto:        map[string]func(string, *tls.Conn) http.RoundTripper{},
		MaxIdleConns:        256,
		MaxIdleConnsPerHost: 32,
		IdleConnTimeout:     90 * time.Second,
		DisableCompression:  true,
	}
	f.auth = &http.Client{
		Transport: &http.Transport{
			DialContext:         (&net.Dialer{Timeout: 10 * time.Second}).DialContext,
			MaxIdleConns:        64,
			MaxIdleConnsPerHost: 64,
			IdleConnTimeout:     90 * time.Second,
			DisableCompression:  true,
		},
		Timeout:       30 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	errorLog := log.New(os.Stderr, "kelso-gw: ", 0)
	f.visitors = &httputil.ReverseProxy{Transport: upstreams, Rewrite: f.rewriteVisitor, ModifyResponse: takeVerdict, ErrorHandler: f.unreachable, ErrorLog: errorLog}
	f.admins = &httputil.ReverseProxy{Transport: upstreams, Rewrite: f.rewriteAdmin, ErrorHandler: f.unreachable, ErrorLog: errorLog}
	return f
}

func randomID() string {
	b := make([]byte, 12)
	rand.Read(b)
	return hex.EncodeToString(b)
}

type listeners struct {
	redirect, visitors, admin, control net.Listener
}

// serve answers on all four listeners until the returned function stops them.
// Stopping keeps the control API up until the controller has stored the counts.
func (f *Frontend) serve(ls listeners) func(context.Context) {
	visitorTLS := &tls.Config{
		MinVersion:     tls.VersionTLS12,
		GetCertificate: f.certs.forHello,
		NextProtos:     []string{"h2", "http/1.1"},
	}
	adminTLS := &tls.Config{
		MinVersion:   tls.VersionTLS12,
		Certificates: []tls.Certificate{f.certs.admin},
		NextProtos:   []string{"h2", "http/1.1"},
	}
	visitors := &http.Server{
		Handler:           http.HandlerFunc(f.serveVisitor),
		ReadHeaderTimeout: 60 * time.Second,
		IdleTimeout:       180 * time.Second,
	}
	redirect := &http.Server{Handler: http.HandlerFunc(f.redirect), ReadHeaderTimeout: 60 * time.Second, IdleTimeout: 180 * time.Second}
	admin := &http.Server{Handler: http.HandlerFunc(f.serveAdmin), ReadHeaderTimeout: 60 * time.Second, IdleTimeout: 180 * time.Second}
	control := &http.Server{Handler: f.controlHandler(), ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 180 * time.Second}
	relayed := &http.Server{
		Handler:           http.HandlerFunc(f.serveVisitor),
		ReadHeaderTimeout: 60 * time.Second,
		IdleTimeout:       180 * time.Second,
		ConnContext: func(ctx context.Context, _ net.Conn) context.Context {
			return context.WithValue(ctx, relayedKey{}, true)
		},
	}
	tunnelsCtx, stopTunnels := context.WithCancel(context.Background())
	fromRelay := &relayListener{conns: make(chan net.Conn), closed: make(chan struct{})}
	f.tunnels.serve, f.tunnels.report = fromRelay.take, f.relayReport
	go f.tunnels.run(tunnelsCtx, &f.routing)

	// The relay routes each connection by SNI. With a wildcard certificate,
	// browsers can reuse an HTTP/2 connection across the app and sign-in
	// hosts, and some do not retry the resulting 421 on a new connection.
	relayTLS := visitorTLS.Clone()
	relayTLS.NextProtos = []string{"http/1.1"}
	go relayed.Serve(tls.NewListener(fromRelay, relayTLS))
	go visitors.Serve(tls.NewListener(ls.visitors, visitorTLS))
	go redirect.Serve(ls.redirect)
	go admin.Serve(tls.NewListener(ls.admin, adminTLS))
	go control.Serve(ls.control)
	return func(ctx context.Context) {
		requests, cancel := context.WithTimeout(ctx, 3*time.Second)
		defer cancel()
		var wg sync.WaitGroup
		for _, s := range []*http.Server{visitors, redirect, admin, relayed} {
			wg.Go(func() {
				if err := s.Shutdown(requests); err != nil {
					_ = s.Close()
				}
			})
		}
		wg.Wait()
		f.endVisits(ctx)
		f.totals.settle(ctx)
		if f.tunnels.open() {
			time.Sleep(tunnelLinger)
		}
		stopTunnels()
		control.Shutdown(ctx)
	}
}

// endVisits ends the visitor requests still open and waits until each has
// counted itself, or ctx ends. Close leaves websockets running, and a request
// it ends counts itself only once its handler returns.
func (f *Frontend) endVisits(ctx context.Context) {
	f.openMu.Lock()
	for _, stop := range f.open {
		stop()
	}
	f.openMu.Unlock()
	for {
		f.openMu.Lock()
		n := len(f.open)
		f.openMu.Unlock()
		if n == 0 {
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(10 * time.Millisecond):
		}
	}
}

// Closing a tunnel drops the last bytes of answers still on their way to the
// relay, so stopping leaves them this long.
const tunnelLinger = 300 * time.Millisecond

type relayedKey struct{}

// relayListener keeps HTTP shutdown separate from tunnel shutdown. Closing
// it refuses new visitors and leaves the tunnel open: Shutdown closes its
// listeners before it waits for requests, and those requests are in the tunnels.
type relayListener struct {
	conns  chan net.Conn
	closed chan struct{}
	once   sync.Once
}

// take passes on a tunnel's visitors until that tunnel closes.
func (l *relayListener) take(tunnel net.Listener) {
	for {
		c, err := tunnel.Accept()
		if err != nil {
			return
		}
		select {
		case l.conns <- c:
		case <-l.closed:
			c.Close()
		}
	}
}

func (l *relayListener) Accept() (net.Conn, error) {
	select {
	case c := <-l.conns:
		return c, nil
	case <-l.closed:
		return nil, net.ErrClosed
	}
}

func (l *relayListener) Close() error {
	l.once.Do(func() { close(l.closed) })
	return nil
}

func (l *relayListener) Addr() net.Addr { return &net.TCPAddr{} }

// visit is what the frontend decides about a request before routing it.
type visit struct {
	via    string
	origin string
	peer   netip.Addr // the client: the TCP peer, or who the relay or web gateway reports
	host   string
	sni    string
	strip  map[string]bool // front-proxy headers, by headerID
	known  bool            // peer is one client on the internet, which a rule may name
	req    *request        // what rules match; nil when no rule may apply
	entry  *entry
	to     *route // the route it was passed to its app by; nil until then. Guarded by openMu
}

func (f *Frontend) serveVisitor(w http.ResponseWriter, r *http.Request) {
	rt := f.routing.Load()
	v := f.newVisit(r, rt)
	// First, and not recorded: it costs little, and does not push the requests
	// that led to it out of the ring.
	if now := time.Now(); v.known && sheddable(v.via, v.peer) {
		if until := f.denials.shedUntil(v.peer, now); !until.IsZero() {
			retryAt(w, until, now)
			refuse(w, r, shedPage, http.StatusTooManyRequests)
			return
		}
	}
	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()
	f.openMu.Lock()
	if cur := f.routing.Load(); cur != rt {
		rt, v = cur, f.newVisit(r, cur)
	}
	v.record(r, rt)
	f.open[v] = cancel
	f.openMu.Unlock()
	defer func() {
		f.openMu.Lock()
		delete(f.open, v)
		f.openMu.Unlock()
	}()
	t := &tracker{ResponseWriter: w, f: f, e: v.entry}
	if rt != nil {
		t.sent = rt.sent[v.host]
	}
	defer t.finish()
	f.route(t, r.WithContext(ctx), v, rt)
}

// swap makes rt the routing and ends the requests it no longer admits, such
// as websockets and streams to an app whose Internet switch went off, or that
// a rule now blocks. A rule keeps its counts across swaps.
func (f *Frontend) swap(rt *routing) {
	f.openMu.Lock()
	defer f.openMu.Unlock()
	old := f.routing.Load()
	rt.carry(old, time.Now())
	// Carry counters across configuration changes, including writes from
	// streams that started with the previous routing.
	// A restart can unregister and register a hostname between Live polls.
	// Retain one generation of removed hosts, never every host ever seen.
	rt.sent = make(map[string]*atomic.Int64, len(rt.hosts)+1)
	track := func(host string) {
		if old != nil && old.sent[host] != nil {
			rt.sent[host] = old.sent[host]
		} else if f.previousSent[host] != nil {
			rt.sent[host] = f.previousSent[host]
		} else {
			rt.sent[host] = new(atomic.Int64)
		}
	}
	if rt.authHost != "" {
		track(rt.authHost)
	}
	for host := range rt.hosts {
		track(host)
	}
	if old != nil {
		f.previousSent = old.sent
	}
	f.routing.Store(rt)
	now := time.Now()
	for v, cancel := range f.open {
		if !rt.keeps(v, now) {
			cancel()
		}
	}
}

func (rt *routing) admits(v *visit) bool {
	switch {
	case v.via == "direct":
		return v.origin == "lan" || rt.directInternet
	case v.via == "web":
		return rt.connectors[v.sni] != nil && rt.offered[v.host]
	}
	// Offered is not enough: the relay carries only the names it was given.
	_, carried := slices.BinarySearch(rt.relayNames, v.host)
	return carried
}

func (r *route) locked(v *visit, now time.Time) bool {
	return v.origin != "lan" && now.Before(r.lockedUntil)
}

// keeps is whether v's open request may go on. route refuses a new one, with
// the reason.
func (rt *routing) keeps(v *visit, now time.Time) bool {
	if !rt.admits(v) || rt.blockedBy(v, now) != nil {
		return false
	}
	if rt.isAuthHost(v.host) {
		return true
	}
	if v.origin != "lan" && !rt.offered[v.host] {
		return false
	}
	rte := rt.hosts[v.host]
	if rte == nil || rte.blocked || rte.locked(v, now) {
		return false
	}
	if v.to != nil && (rte.app != v.to.app || rte.revision != v.to.revision || rte.paused || rte.auth && !v.to.auth) {
		return false
	}
	return true
}

// newVisit is who r came from and by which way in; record adds the rest.
func (f *Frontend) newVisit(r *http.Request, rt *routing) *visit {
	v := &visit{via: "direct", origin: "internet", peer: peerAddr(r.RemoteAddr), host: normalizeHost(r.Host), strip: frontProxyHeaders}
	if r.TLS != nil {
		v.sni = normalizeHost(r.TLS.ServerName)
	}
	var c *connector
	if rt != nil {
		c = rt.connectors[v.sni]
	}
	switch {
	case r.Context().Value(relayedKey{}) != nil:
		v.via = "relay"
	case c != nil:
		v.via, v.strip = "web", c.strip
		if vs := r.Header[c.addressHeader]; len(vs) == 1 {
			if a, err := netip.ParseAddr(strings.TrimSpace(vs[0])); err == nil && a.Zone() == "" {
				v.peer = a.Unmap()
			}
		}
	default:
		v.origin = f.origin(v.peer, r.Header)
	}
	v.known = v.origin == "internet" && (v.via != "direct" || f.attributable(v.peer))
	return v
}

func (v *visit) record(r *http.Request, rt *routing) {
	recorded := v.host
	if rt != nil && rt.connectors[v.host] != nil {
		recorded = "" // a server name is never shown
	}
	path, query, _ := strings.Cut(requestTarget(r), "?")
	if v.known {
		v.req = newRequest(v.peer, v.host, r.Method, path, r.UserAgent())
	}
	if strings.HasPrefix(path, "/.kelso/") {
		path = "/.kelso/"
	}
	v.entry = &entry{
		Time:       time.Now().UTC(),
		Client:     v.peer.String(),
		Origin:     v.origin,
		Via:        v.via,
		Host:       clip(recorded, 253),
		Method:     clip(r.Method, 20),
		Path:       clip(path, 1000),
		QueryNames: queryNames(query),
		UserAgent:  clip(r.UserAgent(), 200),
		Blockable:  v.req != nil,
		req:        v.req,
	}
}

// unknownClient is what apps and the controller are told when a relay or web
// gateway reports an address of a private network: an app may trust those as
// its own LAN. RFC 7600's dummy address is never a real host's.
var unknownClient = netip.AddrFrom4([4]byte{192, 0, 0, 8})

var sharedAddresses = netip.MustParsePrefix("100.64.0.0/10")

// client is the address to pass on for v. The request log keeps the one
// reported.
func (v *visit) client() netip.Addr {
	if v.via != "direct" && (!v.peer.IsGlobalUnicast() || v.peer.IsPrivate() || sharedAddresses.Contains(v.peer)) {
		return unknownClient
	}
	return v.peer
}

func peerAddr(remote string) netip.Addr {
	ap, err := netip.ParseAddrPort(remote)
	if err != nil {
		return netip.Addr{}
	}
	return ap.Addr().Unmap().WithZone("")
}

var frontProxyHeaders = map[string]bool{
	"cf-connecting-ip": true, "cf-ray": true, "cdn-loop": true, "true-client-ip": true,
	"forwarded": true, "via": true, "x-forwarded-for": true, "x-real-ip": true,
}

// origin is "lan" only for a connection from a private, loopback or
// link-local address that is not the container's gateway (where Docker's port
// mapping makes every visitor appear) and that carries no sign of a proxy.
func (f *Frontend) origin(peer netip.Addr, h http.Header) string {
	if f.gateways == nil || f.gateways[peer] {
		return "internet"
	}
	if !peer.IsPrivate() && !peer.IsLoopback() && !peer.IsLinkLocalUnicast() {
		return "internet"
	}
	for k := range h {
		if frontProxyHeaders[headerID(k)] {
			return "internet"
		}
	}
	return "lan"
}

// attributable is whether a direct visitor at peer is that one client. Through
// Docker's port mapping every visitor, the household's too, comes from the
// container's gateway, so no rule may apply there.
func (f *Frontend) attributable(peer netip.Addr) bool {
	if f.gateways == nil {
		return !peer.IsPrivate() && !peer.IsLoopback() && !peer.IsLinkLocalUnicast()
	}
	return !f.gateways[peer]
}

func (f *Frontend) route(w http.ResponseWriter, r *http.Request, v *visit, rt *routing) {
	if t := requestTarget(r); strings.HasPrefix(t, "//") && t != r.URL.RequestURI() {
		http.Error(w, "Bad Request: a path starting with // cannot be passed on as sent", http.StatusBadRequest)
		return
	}
	if rt == nil {
		w.Header().Set("Retry-After", "5")
		http.Error(w, startingPage, http.StatusServiceUnavailable)
		return
	}
	now := time.Now()
	if rl := rt.blockedBy(v, now); rl != nil {
		rl.count.add(1, now)
		f.blocked.Add(1)
		v.entry.Rule = rl.id
		http.Error(w, blockedPage, http.StatusForbidden)
		return
	}
	switch {
	case v.via == "relay" && v.host != v.sni:
		http.Error(w, "Misdirected Request", http.StatusMisdirectedRequest)
		return
	case v.via != "direct" && !rt.admits(v):
		http.NotFound(w, r)
		return
	case !rt.admits(v) && r.Header.Get("Cf-Ray") != "":
		http.Error(w, cloudflarePage, http.StatusForbidden)
		return
	case !rt.admits(v):
		http.Error(w, directPage, http.StatusForbidden)
		return
	}
	// An app that switched to any other protocol would read more requests from
	// the connection, past sign-in and with headers nobody stripped.
	if !strings.EqualFold(strings.Join(r.Header.Values("Upgrade"), ","), "websocket") {
		r.Header.Del("Upgrade")
	}
	r.Header.Del("Http2-Settings")
	if rt.isAuthHost(v.host) {
		v.entry.routed, v.entry.bucket = true, signInBucket
		f.toController(w, r, &hop{target: f.controller, v: v, controller: true})
		return
	}
	rte := rt.hosts[v.host]
	if rte == nil {
		http.NotFound(w, r)
		return
	}
	v.entry.routed, v.entry.App, v.entry.bucket = true, rte.app, rte.app
	// The controller refuses both too, but a flood of these must not reach it.
	if rte.blocked {
		refuse(w, r, "This address is not active.", http.StatusForbidden)
		return
	}
	if v.origin != "lan" && !rt.offered[v.host] {
		refuse(w, r, notPublicPage, http.StatusForbidden)
		return
	}
	if rte.locked(v, now) {
		v.entry.locked = true
		retryAt(w, rte.lockedUntil, now)
		refuse(w, r, lockedPage, http.StatusTooManyRequests)
		return
	}
	if rte.paused || rte.auth && strings.HasPrefix(requestTarget(r), "/.kelso/") {
		f.toController(w, r, &hop{target: f.controller, v: v, take: rte.take, controller: true})
		return
	}
	h := &hop{target: rte.upstream, v: v, take: rte.take}
	supply, ok := f.askAuth(w, r, v, rte)
	if !ok {
		return
	}
	h.auth, h.supply = rte.auth, supply
	f.openMu.Lock()
	v.to = rte
	if cur := f.routing.Load(); cur != nil && cur != rt && !cur.keeps(v, time.Now()) {
		if cancel := f.open[v]; cancel != nil {
			cancel()
		}
	}
	f.openMu.Unlock()
	v.entry.toApp = true
	f.visitors.ServeHTTP(w, withHop(r, h))
}

// refuse answers a browser with text, and anything else with nothing: some TV
// apps crash on a body where they expect the app's.
func refuse(w http.ResponseWriter, r *http.Request, text string, status int) {
	browsing := strings.Contains(r.Header.Get("Accept"), "text/html") || r.Header.Get("Sec-Fetch-Mode") == "navigate"
	if (r.Method == http.MethodGet || r.Method == http.MethodHead) && browsing {
		http.Error(w, text, status)
		return
	}
	w.WriteHeader(status)
}

func retryAt(w http.ResponseWriter, until, now time.Time) {
	w.Header().Set("Retry-After", strconv.Itoa(int(math.Ceil(until.Sub(now).Seconds()))))
}

// countHeader is how the controller says what a request counts as: "1" for a
// possible guess, "0" for one a lockdown refused. Visitors never see it.
const countHeader = "X-Kelso-Gw-Count"

func (e *entry) verdict(h http.Header) {
	switch h.Get(countHeader) {
	case "1":
		e.guess = true
	case "0":
		e.locked = true
	}
	h.Del(countHeader)
}

// takeVerdict believes only the controller: an app may send the header too.
func takeVerdict(resp *http.Response) error {
	if h := resp.Request.Context().Value(hopKey{}).(*hop); h.controller {
		h.v.entry.verdict(resp.Header)
	}
	return nil
}

// controllerBodyLimit holds any form or API call the controller takes. It keeps
// a body in memory or in /tmp, which is memory too, before it checks who sent it.
const controllerBodyLimit = 64 << 10

func limitBody(w http.ResponseWriter, r *http.Request) bool {
	if r.ContentLength > controllerBodyLimit {
		tooLarge(w)
		return false
	}
	r.Body = http.MaxBytesReader(w, r.Body, controllerBodyLimit)
	return true
}

func tooLarge(w http.ResponseWriter) {
	http.Error(w, "Request Entity Too Large", http.StatusRequestEntityTooLarge)
}

func (f *Frontend) toController(w http.ResponseWriter, r *http.Request, h *hop) {
	if limitBody(w, r) {
		f.visitors.ServeHTTP(w, withHop(r, h))
	}
}

func (f *Frontend) serveAdmin(w http.ResponseWriter, r *http.Request) {
	if limitBody(w, r) {
		f.admins.ServeHTTP(w, r)
	}
}

// hop is where a visitor's request goes and what it carries there.
type hop struct {
	target     *url.URL
	v          *visit
	take       map[string]bool
	controller bool
	auth       bool        // replace Cookie and take headers with supply
	supply     http.Header // from /forward-auth
}

type hopKey struct{}

func withHop(r *http.Request, h *hop) *http.Request {
	return r.WithContext(context.WithValue(r.Context(), hopKey{}, h))
}

func (f *Frontend) rewriteVisitor(pr *httputil.ProxyRequest) {
	h := pr.In.Context().Value(hopKey{}).(*hop)
	out := pr.Out
	retarget(pr, h.target)
	stripVisitor(out.Header, h.take, h.v.strip)
	f.setForwarded(out.Header, h.v.client(), pr.In.Host)
	out.Header.Set("X-Kelso-Gw-Public", "1")
	if h.controller {
		setOrigin(out.Header, h.v)
	}
	if h.auth {
		out.Header.Del("Cookie")
		for k, vs := range h.supply {
			out.Header[k] = vs
		}
	} else if !h.controller {
		stripGatewayCookies(out.Header)
	}
}

func stripGatewayCookies(h http.Header) {
	vals := h["Cookie"]
	if len(vals) == 0 {
		return
	}
	var kept []string
	dropped := false
	for _, line := range vals {
		for part := range strings.SplitSeq(line, ";") {
			part = strings.TrimSpace(part)
			if part == "" {
				continue
			}
			name, _, _ := strings.Cut(part, "=")
			switch strings.TrimSpace(name) {
			case "__Host-kelso_gw", "__Host-kelso_gw_host", "__Host-kelso_gw_state", "__Host-kelso_gw_admin":
				dropped = true
				continue
			}
			kept = append(kept, part)
		}
	}
	if !dropped {
		return
	}
	if len(kept) == 0 {
		h.Del("Cookie")
	} else {
		h["Cookie"] = []string{strings.Join(kept, "; ")}
	}
}

func (f *Frontend) rewriteAdmin(pr *httputil.ProxyRequest) {
	retarget(pr, f.admin)
	public := false
	for k := range pr.In.Header {
		public = public || headerID(k) == "x-kelso-gw-public"
	}
	stripVisitor(pr.Out.Header)
	// The marker is how the admin service refuses a request that came through
	// 443, from a route whose upstream is this listener.
	if public {
		pr.Out.Header.Set("X-Kelso-Gw-Public", "1")
	}
	f.setForwarded(pr.Out.Header, peerAddr(pr.In.RemoteAddr), pr.In.Host)
	pr.Out.Header.Set("X-Kelso-Gw-Admin", f.linkKey)
}

// retarget sends the request to target with the visitor's Host, path and
// query as they came. Request trailers are dropped: they would get past the
// header scrubbing.
func retarget(pr *httputil.ProxyRequest, target *url.URL) {
	pr.Out.URL.Scheme, pr.Out.URL.Host = target.Scheme, target.Host
	// Opaque is written as is; a path starting with // would read as a host.
	if path, _, _ := strings.Cut(requestTarget(pr.In), "?"); strings.HasPrefix(path, "/") && !strings.HasPrefix(path, "//") {
		pr.Out.URL.Opaque = path
	}
	pr.Out.URL.RawQuery = pr.In.URL.RawQuery
	pr.Out.Trailer = nil
}

func (f *Frontend) unreachable(w http.ResponseWriter, r *http.Request, err error) {
	if big := (*http.MaxBytesError)(nil); errors.As(err, &big) {
		tooLarge(w)
		return
	}
	if r.Context().Err() == nil {
		log.Printf("kelso-gw: %s for %s is unreachable: %v", r.URL.Host, r.Host, err)
	}
	http.Error(w, "Bad Gateway", http.StatusBadGateway)
}

// headerID names a header family: lower case, with _ read as -.
func headerID(name string) string {
	return strings.ReplaceAll(strings.ToLower(name), "_", "-")
}

// stripVisitor removes a visitor's own copies of what the frontend sets, and
// of the headers in also, by headerID, in any spelling.
func stripVisitor(h http.Header, also ...map[string]bool) {
	for k := range h {
		id := headerID(k)
		if strings.HasPrefix(id, "x-forwarded-") || id == "x-real-ip" || id == "forwarded" ||
			strings.HasPrefix(id, "x-kelso-gw-") || slices.ContainsFunc(also, func(m map[string]bool) bool { return m[id] }) {
			delete(h, k)
		}
	}
}

// forwarded holds what setForwarded sets, by headerID.
var forwarded = map[string]bool{
	"x-forwarded-for": true, "x-real-ip": true, "x-forwarded-host": true, "x-forwarded-proto": true, "x-forwarded-port": true,
}

func (f *Frontend) setForwarded(h http.Header, peer netip.Addr, host string) {
	h.Set("X-Forwarded-For", peer.String())
	h.Set("X-Real-Ip", peer.String())
	h.Set("X-Forwarded-Host", host)
	h.Set("X-Forwarded-Proto", "https")
	h.Set("X-Forwarded-Port", "443")
}

func setOrigin(h http.Header, v *visit) {
	h.Set("X-Kelso-Gw-Origin", v.origin)
	h.Set("X-Kelso-Gw-Via", v.via)
}

var hopByHop = []string{"Connection", "Proxy-Connection", "Keep-Alive", "Proxy-Authenticate",
	"Proxy-Authorization", "Te", "Trailer", "Transfer-Encoding", "Upgrade"}

func removeHopByHop(h http.Header) {
	for _, field := range h["Connection"] {
		for name := range strings.SplitSeq(field, ",") {
			h.Del(strings.TrimSpace(name))
		}
	}
	for _, name := range hopByHop {
		h.Del(name)
	}
}

// askAuth calls /forward-auth. On a 2xx it returns what the app should get in
// place of the visitor's Cookie and take headers; otherwise it has answered
// the visitor.
func (f *Frontend) askAuth(w http.ResponseWriter, r *http.Request, v *visit, rte *route) (http.Header, bool) {
	u := *f.controller
	u.Path, u.RawPath, u.RawQuery = "/forward-auth", "", ""
	req, err := http.NewRequestWithContext(r.Context(), http.MethodGet, u.String(), nil)
	if err != nil {
		http.Error(w, "Bad Gateway", http.StatusBadGateway)
		return nil, false
	}
	h := r.Header.Clone()
	removeHopByHop(h)
	stripVisitor(h, rte.take, v.strip)
	h.Del("Content-Length")
	h.Del("Expect")
	f.setForwarded(h, v.client(), r.Host)
	h.Set("X-Forwarded-Method", r.Method)
	h.Set("X-Forwarded-Uri", requestTarget(r))
	h.Set("X-Kelso-Gw-Public", "1")
	setOrigin(h, v)
	if _, ok := h["User-Agent"]; !ok {
		h["User-Agent"] = []string{""}
	}
	req.Header, req.Host = h, "main"

	resp, err := f.auth.Do(req)
	if err != nil {
		if r.Context().Err() == nil {
			log.Printf("kelso-gw: /forward-auth did not answer for %s: %v", v.host, err)
		}
		http.Error(w, "Bad Gateway", http.StatusBadGateway)
		return nil, false
	}
	defer resp.Body.Close()
	v.entry.verdict(resp.Header)
	const loginHeader = "X-Kelso-Gw-Login"
	v.entry.login = resp.Header.Get(loginHeader) == "1"
	resp.Header.Del(loginHeader)
	if resp.StatusCode/100 == 2 {
		io.Copy(io.Discard, io.LimitReader(resp.Body, authBodyLimit))
		if !rte.auth {
			return nil, true
		}
		supply := http.Header{}
		for _, name := range append([]string{"Cookie"}, rte.takeNames...) {
			for _, val := range resp.Header.Values(name) {
				if val != "" {
					supply.Add(name, val)
				}
			}
		}
		return supply, true
	}
	removeHopByHop(resp.Header)
	for k, vs := range resp.Header {
		id := headerID(k)
		if id == "cookie" || id == "content-length" || rte.take[id] {
			continue
		}
		w.Header()[k] = vs
	}
	if _, ok := w.Header()["Content-Type"]; !ok {
		w.Header()["Content-Type"] = nil // stops Go guessing one
	}
	w.WriteHeader(resp.StatusCode)
	io.Copy(w, io.LimitReader(resp.Body, authBodyLimit))
	return nil, false
}

// redirect answers port 80: names in a domain go to https, others get 404.
func (f *Frontend) redirect(w http.ResponseWriter, r *http.Request) {
	host := stripPort(r.Host)
	rt := f.routing.Load()
	if rt == nil || domainOf(rt.domains, normalizeHost(host)) == "" {
		http.NotFound(w, r)
		return
	}
	target := requestTarget(r)
	if !strings.HasPrefix(target, "/") {
		target = "/"
	}
	code := http.StatusTemporaryRedirect
	if r.Method == http.MethodGet || r.Method == http.MethodHead {
		code = http.StatusFound
	}
	w.Header().Set("Location", "https://"+host+target)
	w.WriteHeader(code)
}

// requestTarget is the path and query as the visitor sent them.
func requestTarget(r *http.Request) string {
	if strings.HasPrefix(r.RequestURI, "/") || r.RequestURI == "*" {
		return r.RequestURI
	}
	return r.URL.RequestURI()
}

func stripPort(hostport string) string {
	if h, _, err := net.SplitHostPort(hostport); err == nil {
		return h
	}
	return hostport
}

func normalizeHost(hostport string) string {
	return strings.TrimSuffix(strings.ToLower(stripPort(hostport)), ".")
}

// tracker records a visitor's request in the ring and the totals: when it
// ends, or when it starts streaming or becomes a websocket.
type tracker struct {
	http.ResponseWriter
	f         *Frontend
	e         *entry
	status    int
	published bool
	sent      *atomic.Int64
}

func (t *tracker) WriteHeader(code int) {
	if t.status == 0 && code >= 200 {
		t.status = code
	}
	t.ResponseWriter.WriteHeader(code)
}

func (t *tracker) Write(p []byte) (int, error) {
	if t.status == 0 {
		t.status = http.StatusOK
	}
	n, err := t.ResponseWriter.Write(p)
	t.wrote(n)
	return n, err
}

func (t *tracker) wrote(n int) {
	t.e.bytes.Add(int64(n))
	if t.sent != nil {
		t.sent.Add(int64(n))
	}
}

func (t *tracker) Flush() {
	if t.status == 0 {
		t.status = http.StatusOK
	}
	t.publish()
	http.NewResponseController(t.ResponseWriter).Flush()
}

func (t *tracker) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	c, brw, err := http.NewResponseController(t.ResponseWriter).Hijack()
	if err != nil {
		return nil, nil, err
	}
	t.status = http.StatusSwitchingProtocols
	t.publish()
	return &countingConn{Conn: c, tracker: t}, brw, nil
}

func (t *tracker) Unwrap() http.ResponseWriter { return t.ResponseWriter }

func (t *tracker) publish() {
	if t.published {
		return
	}
	t.published = true
	t.e.Status = t.status
	if t.e.Status == 0 {
		t.e.Status = http.StatusOK
	}
	t.e.micros.Store(time.Since(t.e.Time).Microseconds())
	t.f.recent.add(t.e)
	t.f.totals.add(t.e)
	t.f.denials.add(t.e, time.Now())
}

func (t *tracker) finish() {
	t.publish()
	t.e.micros.Store(time.Since(t.e.Time).Microseconds())
}

type countingConn struct {
	net.Conn
	tracker *tracker
}

func (c *countingConn) Write(p []byte) (int, error) {
	n, err := c.Conn.Write(p)
	c.tracker.wrote(n)
	return n, err
}
