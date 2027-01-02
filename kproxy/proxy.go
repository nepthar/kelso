package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	headTimeout  = 10 * time.Second
	maxHeadBytes = 64 << 10
)

type openListener struct {
	closer io.Closer
	stop   chan struct{}
}

type Proxy struct {
	engine *Engine
	stats  *Stats
	dial   func(ctx context.Context, network, addr string) (net.Conn, error)
	// Refuses private addresses. nil means dial.
	dialPublic     func(ctx context.Context, network, addr string) (net.Conn, error)
	slots          chan struct{} // outbound client connections
	ingressSlots   chan struct{} // ingress client connections; nil shares slots
	idle           time.Duration // close a connection quiet both ways this long; 0 for never
	udpIdle        time.Duration // 0 uses default udpIdle constant
	maxUDPSessions int           // 0 uses default maxUDPSessions constant

	bind     string             // address listeners bind to; "" for every address
	addrs    map[portKey]string // full listen addresses overriding bind, for 80 and 443
	reserved map[portKey]string // ports used by something other than rules, and what

	mu   sync.Mutex
	open map[portKey]openListener
}

var implicitRules = newRules(DefaultDeny)

func (p *Proxy) apply(r *Rules) error {
	commit, _, err := p.prepare(r)
	if err != nil {
		return err
	}
	commit()
	return nil
}

// A socket outlives a change of kind on its port: each connection asks the
// current rules what its port does. prepare binds new sockets without serving
// them or closing old ones; commit starts them and closes removed ones after
// rules are persisted and swapped.
func (p *Proxy) prepare(r *Rules) (commit func(), rollback func(), err error) {
	for k, l := range r.Listeners {
		if what, ok := p.reserved[k]; ok {
			return nil, nil, fmt.Errorf("kproxy can't add a %s listener on port %d because it already has a %s listener", l.Kind, k.port, what)
		}
	}
	type pending struct {
		key   portKey
		open  openListener
		start func()
	}
	p.mu.Lock()
	if p.open == nil {
		p.open = map[portKey]openListener{}
	}
	var bound []pending
	for k, l := range r.Listeners {
		if _, ok := p.open[k]; ok {
			continue
		}
		ol, start, berr := p.bindOn(k, l.String())
		if berr != nil {
			for _, b := range bound {
				b.open.closer.Close()
			}
			p.mu.Unlock()
			return nil, nil, berr
		}
		bound = append(bound, pending{k, ol, start})
	}
	p.mu.Unlock()

	rollback = func() {
		for _, b := range bound {
			b.open.closer.Close()
		}
	}
	commit = func() {
		p.mu.Lock()
		for _, b := range bound {
			p.open[b.key] = b.open
			b.start()
		}
		for k, ol := range p.open {
			if _, ok := r.Listeners[k]; !ok {
				close(ol.stop)
				ol.closer.Close()
				delete(p.open, k)
			}
		}
		p.mu.Unlock()
	}
	return commit, rollback, nil
}

func (p *Proxy) bindOn(k portKey, name string) (openListener, func(), error) {
	addr, ok := p.addrs[k]
	if !ok {
		addr = net.JoinHostPort(p.bind, strconv.Itoa(k.port))
	}
	stop := make(chan struct{})
	if k.udp {
		pc, err := net.ListenPacket("udp4", addr)
		if err != nil {
			return openListener{}, nil, err
		}
		start := func() {
			log.Printf("kproxy: listening on %s/udp", pc.LocalAddr())
			go p.relayUDP(pc, stop, name, p.udpTarget(k.port))
		}
		return openListener{pc, stop}, start, nil
	}
	ln, err := net.Listen("tcp4", addr)
	if err != nil {
		return openListener{}, nil, err
	}
	start := func() {
		log.Printf("kproxy: listening on %s", ln.Addr())
		go p.serve(ln, stop, k.port, p.handleTCP(k.port))
	}
	return openListener{ln, stop}, start, nil
}

func (p *Proxy) slotPool(port int) chan struct{} {
	if p.ingressSlots != nil {
		if l := p.listener(false, port); l != nil && l.Ingress {
			return p.ingressSlots
		}
	}
	return p.slots
}

// Stops accepting while every slot is taken, so excess connections wait in
// the kernel's listen backlog.
func (p *Proxy) serve(ln net.Listener, stop <-chan struct{}, port int, handle func(net.Conn)) {
	for {
		c, err := ln.Accept()
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return
			}
			log.Printf("%s: %v", ln.Addr(), err)
			select {
			case <-stop:
				return
			case <-time.After(50 * time.Millisecond):
			}
			continue
		}
		pool := p.slotPool(port)
		select {
		case pool <- struct{}{}:
		case <-stop:
			c.Close()
			return
		}
		go func() {
			defer func() {
				c.Close()
				<-pool
			}()
			handle(c)
		}()
	}
}

func (p *Proxy) listener(udp bool, port int) *Listener {
	r := p.engine.rules()
	if r == nil {
		r = implicitRules
	}
	return r.Listeners[portKey{udp, port}]
}

func (p *Proxy) handleTCP(port int) func(net.Conn) {
	return func(c net.Conn) {
		l := p.listener(false, port)
		if l == nil {
			return
		}
		switch l.Kind {
		case KindHTTP:
			p.handleHTTP(c, port)
		case KindTLS:
			p.handleTLS(c, port)
		case KindTCP:
			p.forwardTCP(c, l)
		}
	}
}

type recorder struct {
	r   io.Reader
	buf bytes.Buffer
}

func (r *recorder) Read(b []byte) (int, error) {
	n, err := r.r.Read(b)
	r.buf.Write(b[:n])
	return n, err
}

type helloConn struct {
	net.Conn
	rec *recorder
}

func (c helloConn) Read(b []byte) (int, error)  { return c.rec.Read(b) }
func (c helloConn) Write(b []byte) (int, error) { return 0, io.ErrClosedPipe }

var errHelloRead = errors.New("client hello read")

var httpReaderPool = sync.Pool{New: func() any { return bufio.NewReaderSize(nil, 4096) }}

func readSNI(c net.Conn) (string, []byte) {
	rec := &recorder{r: io.LimitReader(c, maxHeadBytes)}
	rec.buf.Grow(512)
	var sni string
	cfg := &tls.Config{GetConfigForClient: func(h *tls.ClientHelloInfo) (*tls.Config, error) {
		sni = h.ServerName
		return nil, errHelloRead
	}}
	tls.Server(helloConn{c, rec}, cfg).Handshake()
	return sni, rec.buf.Bytes()
}

// access_denied fatal alert
var tlsAccessDenied = []byte{21, 3, 3, 0, 2, 2, 49}

func (p *Proxy) handleTLS(c net.Conn, port int) {
	c.SetReadDeadline(time.Now().Add(headTimeout))
	host, head := readSNI(c)
	c.SetReadDeadline(time.Time{})

	o, ctr, addr, byName := p.route(host, KindTLS, port)
	switch o {
	case Denied:
		c.SetWriteDeadline(time.Now().Add(headTimeout))
		c.Write(tlsAccessDenied)
		return
	case TimedOut:
		return
	}
	up, err := p.dialer(byName)(context.Background(), "tcp4", addr)
	if err != nil {
		log.Printf("tls :%d %s: %v", port, host, err)
		return
	}
	defer up.Close()
	pipe(c, up, head, ctr, p.idle)
}

func parseHostHeader(s string) (string, bool) {
	host := s
	if strings.ContainsRune(s, ':') {
		h, port, err := net.SplitHostPort(s)
		if err != nil || !validPort(port) {
			return "", false
		}
		host = h
	}
	if !validHost(normHost(host)) {
		return "", false
	}
	return host, true
}

// rawHostHeader scans all recorded HTTP headers for Host lines, because
// http.ReadRequest drops Host headers and silently accepts duplicates.
func rawHostHeader(raw []byte) (host string, count int) {
	// Skip the request line.
	i := bytes.IndexByte(raw, '\n')
	if i < 0 {
		return "", 0
	}
	rest := raw[i+1:]
	for len(rest) > 0 {
		var line []byte
		if j := bytes.IndexByte(rest, '\n'); j >= 0 {
			line, rest = rest[:j], rest[j+1:]
		} else {
			line, rest = rest, nil
		}
		line = bytes.TrimSuffix(line, []byte{'\r'})
		if len(line) == 0 {
			break
		}
		if len(line) >= 5 && strings.EqualFold(string(line[:5]), "host:") {
			host = strings.TrimSpace(string(line[5:]))
			count++
		}
	}
	return host, count
}

func readHost(c net.Conn) (string, []byte) {
	rec := &recorder{r: io.LimitReader(c, maxHeadBytes)}
	rec.buf.Grow(512)
	br := httpReaderPool.Get().(*bufio.Reader)
	br.Reset(rec)
	req, err := http.ReadRequest(br)
	br.Reset(nil)
	httpReaderPool.Put(br)
	if err != nil {
		return "", rec.buf.Bytes()
	}
	rawHost, count := rawHostHeader(rec.buf.Bytes())
	if count != 1 {
		return "", rec.buf.Bytes()
	}
	host, ok := parseHostHeader(rawHost)
	if !ok {
		return "", rec.buf.Bytes()
	}
	if req.URL.Host != "" {
		urlHost, ok := parseHostHeader(req.URL.Host)
		if !ok || normHost(urlHost) != normHost(host) {
			return "", rec.buf.Bytes()
		}
	}
	return host, rec.buf.Bytes()
}

func (p *Proxy) handleHTTP(c net.Conn, port int) {
	c.SetReadDeadline(time.Now().Add(headTimeout))
	host, head := readHost(c)
	c.SetReadDeadline(time.Time{})

	o, ctr, addr, byName := p.route(host, KindHTTP, port)
	switch o {
	case Denied:
		c.SetWriteDeadline(time.Now().Add(headTimeout))
		writeHTTPError(c, 503, "blocked by egress proxy")
		return
	case TimedOut:
		return
	}
	up, err := p.dialer(byName)(context.Background(), "tcp4", addr)
	if err != nil {
		log.Printf("http :%d %s: %v", port, host, err)
		c.SetWriteDeadline(time.Now().Add(headTimeout))
		writeHTTPError(c, 502, "upstream unreachable")
		return
	}
	defer up.Close()
	pipe(c, up, head, ctr, p.idle)
}

func writeHTTPError(c net.Conn, code int, msg string) {
	fmt.Fprintf(c, "HTTP/1.1 %d %s\r\nRetry-After: 60\r\nContent-Type: text/plain\r\n"+
		"Content-Length: %d\r\nConnection: close\r\n\r\n%s\n",
		code, http.StatusText(code), len(msg)+1, msg)
}

// Reads nothing before dialing, so protocols where the server speaks first work.
func (p *Proxy) forwardTCP(c net.Conn, l *Listener) {
	rule := l.fixed()
	ctr := p.stats.conn(rule.Name, l.String(), false)
	ctr.record(Allowed, false)
	up, err := p.dial(context.Background(), "tcp4", rule.Dest)
	if err != nil {
		log.Printf("%s %s: %v", l, rule.Name, err)
		return
	}
	defer up.Close()
	pipe(c, up, nil, ctr, p.idle)
}

type udpRule struct {
	addr   string
	name   string
	scheme string
}

func (p *Proxy) udpTarget(port int) func() udpRule {
	return func() udpRule {
		l := p.listener(true, port)
		if l == nil {
			return udpRule{}
		}
		rule := l.fixed()
		return udpRule{addr: rule.Dest, name: rule.Name, scheme: l.String()}
	}
}

// A destination taken from the name a client asked for may only be public,
// since whoever runs that name's DNS chooses it.
func (p *Proxy) dialer(byName bool) func(context.Context, string, string) (net.Conn, error) {
	if byName && p.dialPublic != nil {
		return p.dialPublic
	}
	return p.dial
}

// A missing, invalid, or IP-literal name is always denied under other_denied.
func (p *Proxy) route(host string, kind Kind, port int) (o Outcome, ctr *counters, addr string, byName bool) {
	name := normHost(host)
	var scheme string
	if l := p.listener(false, port); l != nil && l.Kind == kind {
		scheme = l.String()
	} else {
		scheme = listenerName(kind, port, false)
	}
	if !validHost(name) {
		ctr := p.stats.conn(otherDeniedDomain, scheme, true)
		ctr.record(Denied, false)
		return Denied, ctr, "", false
	}
	o, held, rule := p.engine.Check(context.Background(), kind, port, name)
	domain := rootDomain(name)
	if domain == "" {
		domain = name
	}
	ctr = p.stats.conn(domain, scheme, o != Allowed)
	ctr.record(o, held)
	if o != Allowed {
		return o, ctr, "", false
	}
	switch {
	case rule.Dest == "":
		return o, ctr, net.JoinHostPort(name, strconv.Itoa(port)), true
	case rule.byName:
		return o, ctr, net.JoinHostPort(name, rule.destPort), true
	default:
		return o, ctr, rule.Dest, false
	}
}

func closeWrite(c net.Conn) {
	if cw, ok := c.(interface{ CloseWrite() error }); ok {
		cw.CloseWrite()
		return
	}
	c.Close()
}

// Quiet times are monotonic nanoseconds since start; 0 means not quiet.
type link struct {
	start time.Time
	idle  time.Duration
	// When each direction first found a whole deadline pass with no bytes; 0
	// while it is moving them. A direction only reports when its copy returns,
	// so "bytes moved lately" can't be read from here, but "none since" can.
	quiet    [2]atomic.Int64
	halfIdle time.Duration // the limit once one side has finished sending
	half     atomic.Bool   // one side has
	tally    time.Duration // how often a copy returns to count; 0 for only at the limit
}

func (l *link) now() int64 {
	if n := int64(time.Since(l.start)); n > 0 {
		return n
	}
	return 1
}

// 0 is no deadline. Once quiet under a finite limit, wake less often than tally.
func (l *link) wait(limit time.Duration, quiet bool) time.Duration {
	w := limit / 2
	t := l.tally
	if quiet && limit > 0 && t > 0 && t < quietTally {
		t = quietTally
	}
	if t > 0 && (w == 0 || t < w) {
		return t
	}
	return w
}

func (l *link) limit() time.Duration {
	if l.half.Load() && (l.idle == 0 || l.halfIdle < l.idle) {
		return l.halfIdle
	}
	return l.idle
}

// A direction that has finished sending counts as quiet.
func (l *link) expired() bool {
	a, b, limit := l.quiet[0].Load(), l.quiet[1].Load(), l.limit()
	return limit > 0 && a != 0 && b != 0 && l.now()-max(a, b) >= int64(limit)
}

func pipe(client, up net.Conn, head []byte, ctr *counters, idle time.Duration) {
	relay(client, up, head, ctr, &link{start: time.Now(), idle: idle, halfIdle: halfCloseTimeout, tally: tallyEvery})
}

func relay(client, up net.Conn, head []byte, ctr *counters, l *link) {
	if l.start.IsZero() {
		l.start = time.Now()
	}
	if len(head) > 0 {
		up.SetWriteDeadline(time.Now().Add(headTimeout))
		if _, err := up.Write(head); err != nil {
			return
		}
		up.SetWriteDeadline(time.Time{})
		ctr.bytesOut.Add(int64(len(head)))
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		copyCounting(client, up, &ctr.bytesIn, l, 0)
	}()
	copyCounting(up, client, &ctr.bytesOut, l, 1)
	<-done
}

const (
	copyChunk = 1 << 20

	// halfCloseTimeout is how long a connection may stay quiet once one side
	// has finished sending, so a peer that never closes can't hold it for the
	// whole idle timeout, or forever without one.
	halfCloseTimeout = 30 * time.Second

	tallyEvery = time.Second
	quietTally = 10 * time.Second
)

var copyBufPool = sync.Pool{New: func() any {
	b := make([]byte, 32<<10)
	return &b
}}

type writerOnly struct{ io.Writer }

// dst and src must stay unwrapped *net.TCPConns (an *io.LimitedReader is
// fine) for Linux to splice, which is why counts and quiet are found by read
// deadlines rather than by watching the bytes. On EOF it wakes the other
// direction to take up the shorter limit.
func copyCounting(dst, src net.Conn, n *atomic.Int64, l *link, dir int) {
	var w io.Writer = dst
	var buf []byte
	if runtime.GOOS != "linux" {
		// Hide (*net.TCPConn).ReadFrom on non-Linux so io.CopyBuffer uses the
		// pooled buffer instead of ReadFrom falling back to an unpooled io.Copy.
		w = writerOnly{dst}
		bp := copyBufPool.Get().(*[]byte)
		defer copyBufPool.Put(bp)
		buf = *bp
	}
	lr := io.LimitedReader{R: src}
	for {
		limit := l.limit()
		var writeDL time.Time
		if limit > 0 {
			writeDL = time.Now().Add(limit)
			dst.SetWriteDeadline(writeDL)
		}
		if wait := l.wait(limit, l.quiet[dir].Load() != 0); wait > 0 {
			src.SetReadDeadline(time.Now().Add(wait))
			if l.limit() != limit {
				continue // the other side finished meanwhile, and its wake-up was overwritten
			}
		}
		lr.N = copyChunk
		k, err := io.CopyBuffer(w, &lr, buf)
		n.Add(k)
		timedOut := errors.Is(err, os.ErrDeadlineExceeded)
		// Check write-deadline expiry before k > 0: a stalled dst can time out
		// mid-chunk with buffered bytes already read from src and now lost.
		if timedOut && limit > 0 && !time.Now().Before(writeDL) {
			dst.Close()
			src.Close()
			return
		}
		if k > 0 {
			l.quiet[dir].Store(0)
		} else if timedOut {
			l.quiet[dir].CompareAndSwap(0, l.now())
		}
		if timedOut && !l.expired() {
			continue
		}
		if err != nil {
			dst.Close()
			src.Close()
			return
		}
		if k < copyChunk {
			closeWrite(dst)
			l.quiet[dir].Store(l.now())
			l.half.Store(true)
			dst.SetReadDeadline(time.Now().Add(l.halfIdle / 2))
			return
		}
	}
}
