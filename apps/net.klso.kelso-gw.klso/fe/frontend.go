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
	startingPage  = "Service unavailable. Try again in a moment."
	limitedPage   = "Too many requests. Try again later."
	forbiddenPage = "Forbidden"
	notFoundPage  = "404 page not found"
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
	via           string
	origin        string
	peer, visitor netip.Addr
	host, sni     string
	source        *connector
	strip         map[string]bool
	known         bool
	refusal       string
	req           *request // what rules match; nil when no rule may apply
	entry         *entry
	to            *route // the route it was passed to its app by; nil until then. Guarded by openMu
}

func (f *Frontend) serveVisitor(w http.ResponseWriter, r *http.Request) {
	rt := f.routing.Load()
	v := f.newVisit(r, rt)
	// First, and not recorded: it costs little, and does not push the requests
	// that led to it out of the ring.
	if now := time.Now(); v.known && sheddable(v.via, v.visitor) {
		if until := f.denials.shedUntil(v.visitor, now); !until.IsZero() {
			retryAt(w, until, now)
			refuse(w, r, limitedPage, http.StatusTooManyRequests)
			return
		}
	}
	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()
	f.openMu.Lock()
	if cur := f.routing.Load(); cur != rt {
		rt, v = cur, f.newVisit(r, cur)
	}
	v.record(r)
	f.open[v] = cancel
	f.openMu.Unlock()
	defer func() {
		f.openMu.Lock()
		delete(f.open, v)
		f.openMu.Unlock()
	}()
	if v.refusal == "missing-visitor" || v.refusal == "invalid-visitor" {
		f.recent.add(v.entry)
		panic(http.ErrAbortHandler) // Close HTTP/1 or reset just this HTTP/2 stream.
	}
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
	if v.refusal != "" || v.origin != "lan" && rt.internetOff {
		return false
	}
	switch v.via {
	case "direct":
		if rt.sourcePeers[v.peer] {
			return false
		}
		if v.origin == "lan" {
			return !rt.localOff
		}
		return len(rt.offered) > 0
	case "web":
		c := rt.connectors[v.sni]
		return c != nil && *c == *v.source && rt.offered[v.host]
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
	if v.to != nil && (rte.app != v.to.app || rte.revision != v.to.revision || rte.paused) {
		return false
	}
	return true
}

// newVisit is who r came from and by which way in; record adds the rest.
func (f *Frontend) newVisit(r *http.Request, rt *routing) *visit {
	peer := peerAddr(r.RemoteAddr)
	v := &visit{via: "direct", origin: "internet", peer: peer, host: normalizeHost(r.Host)}
	if r.TLS != nil {
		v.sni = strings.TrimSuffix(strings.ToLower(r.TLS.ServerName), ".")
	}
	if rt == nil {
		return v
	}
	v.strip = rt.sourceHeaders
	switch {
	case r.Context().Value(relayedKey{}) != nil:
		v.via, v.visitor = "relay", peer
	case rt.connectors[v.sni] != nil:
		v.via, v.source = "web", rt.connectors[v.sni]
		if peer != v.source.peer {
			v.refusal = "wrong-peer"
		} else {
			v.visitor, v.refusal = v.source.address(r.Header)
		}
	case sourceName.MatchString(v.sni) || rt.sourcePeers[peer]:
		v.refusal = "wrong-server-name"
	default:
		v.visitor = peer
		for k := range r.Header {
			if id := headerID(k); untrustedProxyHeaders[id] || v.strip[id] {
				v.refusal = "untrusted-proxy"
				break
			}
		}
		if v.refusal == "" {
			v.origin = f.origin(peer, r.Header, rt)
		}
	}
	v.known = v.visitor.IsValid() && v.origin == "internet" && (v.via != "direct" || f.attributable(peer))
	return v
}

func (c *connector) address(h http.Header) (netip.Addr, string) {
	values := h.Values(c.addressHeader)
	if len(values) == 0 {
		return netip.Addr{}, "missing-visitor"
	}
	last := values[len(values)-1]
	if c.addressHeader == "X-Forwarded-For" {
		// Only the last item of the last field is vouched for by this source.
		last = last[strings.LastIndexByte(last, ',')+1:]
	} else if len(values) != 1 {
		return netip.Addr{}, "invalid-visitor"
	}
	ip, err := netip.ParseAddr(strings.Trim(last, " \t"))
	if err != nil || ip.Zone() != "" {
		return netip.Addr{}, "invalid-visitor"
	}
	return ip.Unmap(), ""
}

func (v *visit) record(r *http.Request) {
	recorded := v.host
	if sourceName.MatchString(v.host) {
		recorded = "" // a server name is never shown
	}
	path, query, _ := strings.Cut(requestTarget(r), "?")
	if v.known {
		v.req = newRequest(v.visitor, v.host, r.Method, path, r.UserAgent())
	}
	if strings.HasPrefix(path, "/.kelso/") {
		path = "/.kelso/"
	}
	client := ""
	if v.visitor.IsValid() {
		client = v.visitor.String()
	}
	v.entry = &entry{
		Peer:       v.peer.String(),
		Refusal:    v.refusal,
		Time:       time.Now().UTC(),
		Client:     client,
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
	if v.source != nil {
		v.entry.Source = v.source.name
	}
}

// unknownClient is what apps see when a relay or source
// reports an address of a private network: an app may trust those as
// its own LAN. RFC 7600's dummy address is never a real host's.
var unknownClient = netip.AddrFrom4([4]byte{192, 0, 0, 8})

var sharedAddresses = netip.MustParsePrefix("100.64.0.0/10")

// client is the address to pass on for v. The request log keeps the one
// reported.
func (v *visit) client() netip.Addr {
	if v.via != "direct" && (!v.visitor.IsGlobalUnicast() || v.visitor.IsPrivate() || sharedAddresses.Contains(v.visitor)) {
		return unknownClient
	}
	return v.visitor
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

var untrustedProxyHeaders = map[string]bool{
	"cf-connecting-ip": true, "cf-ray": true, "true-client-ip": true,
	"forwarded": true, "x-forwarded-for": true, "x-real-ip": true,
}

// origin is "lan" only for a connection from a private, loopback, link-local
// or configured local address that is not the container's gateway (where
// Docker's port mapping makes every visitor appear) and that carries no sign
// of a proxy.
func (f *Frontend) origin(peer netip.Addr, h http.Header, rt *routing) string {
	if f.gateways == nil || f.gateways[peer] {
		return "internet"
	}
	local := peer.IsPrivate() || peer.IsLoopback() || peer.IsLinkLocalUnicast() ||
		rt != nil && slices.ContainsFunc(rt.localSubnets, func(p netip.Prefix) bool { return p.Contains(peer) })
	if !local {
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
		http.Error(w, "Bad Request", http.StatusBadRequest)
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
		http.Error(w, forbiddenPage, http.StatusForbidden)
		return
	}
	switch {
	case v.refusal != "":
		http.Error(w, forbiddenPage, http.StatusForbidden)
		return
	case v.via == "relay" && v.host != v.sni:
		http.Error(w, "Misdirected Request", http.StatusMisdirectedRequest)
		return
	case v.via != "direct" && !rt.admits(v):
		refuse(w, r, notFoundPage, http.StatusNotFound)
		return
	case !rt.admits(v):
		http.Error(w, forbiddenPage, http.StatusForbidden)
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
	if v.origin != "lan" && !rt.offered[v.host] {
		refuse(w, r, notFoundPage, http.StatusNotFound)
		return
	}
	rte := rt.hosts[v.host]
	if rte == nil {
		http.NotFound(w, r)
		return
	}
	v.entry.routed, v.entry.App, v.entry.bucket = true, rte.app, rte.app
	// The controller refuses these too, but a flood of them must not reach it.
	if rte.blocked {
		refuse(w, r, forbiddenPage, http.StatusForbidden)
		return
	}
	if rte.locked(v, now) {
		v.entry.locked = true
		retryAt(w, rte.lockedUntil, now)
		refuse(w, r, limitedPage, http.StatusTooManyRequests)
		return
	}
	if rte.paused {
		refuse(w, r, forbiddenPage, http.StatusForbidden)
		return
	}
	if strings.HasPrefix(requestTarget(r), "/.kelso/") {
		f.toController(w, r, &hop{target: f.controller, v: v, take: rte.take, controller: true})
		return
	}
	h := &hop{target: rte.upstream, v: v, take: rte.take}
	supply, ok := f.askAuth(w, r, v, rte)
	if !ok {
		return
	}
	h.supply = supply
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
	supply     http.Header // from /forward-auth: replaces Cookie and take headers
}

type hopKey struct{}

func withHop(r *http.Request, h *hop) *http.Request {
	return r.WithContext(context.WithValue(r.Context(), hopKey{}, h))
}

func (f *Frontend) rewriteVisitor(pr *httputil.ProxyRequest) {
	h := pr.In.Context().Value(hopKey{}).(*hop)
	out := pr.Out
	retarget(pr, h.target)
	stripVisitor(out.Header, h.take, frontProxyHeaders, h.v.strip)
	f.setForwarded(out.Header, h.v.client(), pr.In.Host)
	out.Header.Set("X-Kelso-Gw-Public", "1")
	if h.controller {
		setOrigin(out.Header, h.v)
		return
	}
	// An app sees only the cookies the controller passes on, never its own.
	out.Header.Del("Cookie")
	for k, vs := range h.supply {
		out.Header[k] = vs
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
	if v.source != nil {
		h.Set("X-Kelso-Gw-Source", v.source.name)
		h.Set("X-Kelso-Gw-Visitor", v.visitor.String())
	}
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
	stripVisitor(h, rte.take, frontProxyHeaders, v.strip)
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
