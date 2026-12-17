package relay

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"os"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/caa"
	"github.com/nepthar/kelso/bouncer/testkit"
	"github.com/nepthar/kelso/bouncer/tunnel"
	"github.com/quic-go/quic-go"
)

var here = netip.MustParseAddr("203.0.113.10")

// startRelay runs a relay on loopback. With AllowSuffixes, every name points
// here and has a good CAA record unless cfg says otherwise.
func startRelay(t *testing.T, cfg Config) (*Relay, *testkit.Lines) {
	t.Helper()
	cfg.TLSAddr, cfg.QUICAddr = "127.0.0.1:0", "127.0.0.1:0"
	if cfg.Key == "" {
		cfg.Key = testkit.Key
	}
	if len(cfg.AllowSuffixes) > 0 {
		if cfg.PublicIPs == nil {
			cfg.PublicIPs = []netip.Addr{here}
		}
		if cfg.LookupIP == nil {
			cfg.LookupIP = func(context.Context, string) ([]netip.Addr, error) { return []netip.Addr{here}, nil }
		}
		if cfg.CAAResolver == nil {
			cfg.CAAResolver = &caa.Resolver{Servers: []string{testkit.ServeGoodCAA(t)}}
		}
	}
	cfg.CounterInterval = 20 * time.Millisecond
	var lines *testkit.Lines
	cfg.Logger, lines = testkit.Logger(t, "relay: ")
	r, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		_ = r.Run(ctx)
		close(done)
	}()
	t.Cleanup(func() { cancel(); <-done })
	return r, lines
}

// home speaks the wire protocol directly, without tunnel.Client.
type home struct {
	conn    *quic.Conn
	control *quic.Stream
	replies *tunnel.MessageReader
}

// dialHome opens a tunnel and proves the test key, then checks the relay's
// answer. A relay that refuses the key, or does not answer, is an error.
func dialHome(t *testing.T, r *Relay, cert *tls.Certificate) (*home, error) {
	t.Helper()
	h, err := dialUnproven(t, r, cert)
	if err != nil {
		return nil, err
	}
	state := h.conn.ConnectionState().TLS
	proof, _ := tunnel.Proof(testkit.Key, tunnel.HomeSide, state)
	want, _ := tunnel.Proof(testkit.Key, tunnel.RelaySide, state)
	if _, err := h.control.Write(proof); err != nil {
		return nil, err
	}
	got := make([]byte, tunnel.ProofSize)
	_ = h.control.SetReadDeadline(time.Now().Add(5 * time.Second))
	if _, err := io.ReadFull(h.control, got); err != nil {
		return h, err // closedWith has the reason, if the relay closed it
	}
	if string(got) != string(want) {
		t.Fatal("the relay's proof is wrong")
	}
	return h, nil
}

// dialUnproven opens a tunnel and its control stream and sends nothing.
func dialUnproven(t *testing.T, r *Relay, cert *tls.Certificate) (*home, error) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	// Bound to IPv4: on macOS, a program with the same port there would get the
	// replies to the socket quic.DialAddr makes.
	udp, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	t.Cleanup(func() { _ = udp.Close() })
	conn, err := quic.Dial(ctx, udp, r.quic.Addr(), &tls.Config{
		Certificates:       []tls.Certificate{*cert},
		InsecureSkipVerify: true,
		NextProtos:         []string{tunnel.ALPN},
	}, &quic.Config{})
	if err != nil {
		return nil, err
	}
	t.Cleanup(func() { _ = conn.CloseWithError(0, "") })
	control, err := conn.OpenStreamSync(ctx)
	if err != nil {
		return nil, err
	}
	return &home{conn, control, tunnel.NewMessageReader(control)}, nil
}

// closedWith waits for the relay to close h and returns its reason.
func (h *home) closedWith(t *testing.T) *quic.ApplicationError {
	t.Helper()
	select {
	case <-h.conn.Context().Done():
	case <-time.After(5 * time.Second):
		t.Fatal("the relay kept the tunnel open")
	}
	var app *quic.ApplicationError
	if !errors.As(context.Cause(h.conn.Context()), &app) || !app.Remote {
		t.Fatalf("closed by %v, not by the relay", context.Cause(h.conn.Context()))
	}
	return app
}

func (h *home) send(t *testing.T, msg any) {
	t.Helper()
	b, ok := msg.(string)
	if !ok {
		if err := tunnel.WriteMessage(h.control, msg); err != nil {
			t.Fatal(err)
		}
		return
	}
	if _, err := io.WriteString(h.control, b+"\n"); err != nil {
		t.Fatal(err)
	}
}

// reply returns the next status or refusal, skipping counters.
func (h *home) reply(t *testing.T) tunnel.Reply {
	t.Helper()
	_ = h.control.SetReadDeadline(time.Now().Add(5 * time.Second))
	for {
		var rep tunnel.Reply
		if err := h.replies.Read(&rep); err != nil {
			t.Fatal(err)
		}
		if rep.Type != tunnel.ReplyCounters {
			return rep
		}
	}
}

func TestControlProtocol(t *testing.T) {
	pki := testkit.New(t)
	r, _ := startRelay(t, Config{Roots: pki.Roots})
	h, err := dialHome(t, r, pki.Issue(t, "*.example.test"))
	if err != nil {
		t.Fatal(err)
	}
	time.Sleep(100 * time.Millisecond)
	if r.HasRoute("a.example.test") {
		t.Fatal("a route exists before the first message")
	}

	h.send(t, tunnel.Registration{Revision: 1, Names: []string{"a.example.test"}})
	if rep := h.reply(t); rep.Type != tunnel.ReplyStatus || rep.Revision != 1 || rep.Names[0].State != tunnel.Accepted {
		t.Fatalf("first message: %+v", rep)
	}

	refusals := []struct {
		msg  any
		want string
	}{
		{tunnel.Registration{Revision: 1, Names: []string{"b.example.test"}}, "not newer"},
		{tunnel.Registration{Revision: 2, Names: []string{"B.example.test"}}, "not a lowercase hostname"},
		{tunnel.Registration{Revision: 2, Filters: []tunnel.Filter{{ID: ""}}}, "filter id"},
		{tunnel.Registration{Revision: 2, Filters: []tunnel.Filter{{ID: "x", ExpiresIn: -1}}}, "negative"},
		{tunnel.Registration{Revision: 2, Names: make([]string, tunnel.MaxNames+1)}, "limit"},
		{`{"revision": 2, "filters": [{"id": "x", "cidrs": ["300.1.1.1/8"]}]}`, "malformed"},
		{"{", "malformed"},
	}
	for _, tc := range refusals {
		h.send(t, tc.msg)
		if rep := h.reply(t); rep.Type != tunnel.ReplyRefused || !strings.Contains(rep.Error, tc.want) {
			t.Errorf("%v: got %+v, want a refusal containing %q", tc.msg, rep, tc.want)
		}
	}
	if !r.HasRoute("a.example.test") || r.HasRoute("b.example.test") {
		t.Fatal("a refused message changed the registration")
	}

	h.send(t, tunnel.Registration{Revision: 5})
	if rep := h.reply(t); rep.Type != tunnel.ReplyStatus || rep.Revision != 5 {
		t.Fatalf("empty registration: %+v", rep)
	}
	if r.HasRoute("a.example.test") {
		t.Fatal("a name outlived its registration")
	}

	h.send(t, strings.Repeat("x", tunnel.MaxMessageSize+1))
	_ = h.control.SetReadDeadline(time.Now().Add(5 * time.Second))
	for {
		var rep tunnel.Reply
		if err := h.replies.Read(&rep); err != nil {
			break
		}
	}
	select {
	case <-h.conn.Context().Done():
	case <-time.After(5 * time.Second):
		t.Fatal("an oversized message did not close the tunnel")
	}
}

// With -allow-suffix the key is checked before the certificate, so a
// stranger learns nothing about what the relay accepts.
func TestCertificateChecks(t *testing.T) {
	trusted, rogue := testkit.New(t), testkit.New(t)
	r, lines := startRelay(t, Config{Roots: trusted.Roots, AllowSuffixes: []string{"example.test"}})
	refused := map[string]*tls.Certificate{
		"untrusted CA":     rogue.Issue(t, "a.example.test"),
		"lookalike suffix": trusted.Issue(t, "evilexample.test"),
	}
	for name, cert := range refused {
		h, err := dialHome(t, r, cert)
		if h == nil {
			t.Fatalf("%s: %v", name, err)
		}
		if app := h.closedWith(t); !strings.HasPrefix(app.ErrorMessage, "certificate refused: ") {
			t.Errorf("%s: closed with %q", name, app.ErrorMessage)
		}
		if r.HasRoute("a.example.test") || r.HasRoute("evilexample.test") {
			t.Errorf("%s: a route was registered", name)
		}
	}
	if !lines.Contains("certificate refused: certificate has no name this relay accepts") {
		t.Error("a refused certificate was not logged")
	}

	// A wrong key is refused before the relay looks at the certificate.
	h, err := dialUnproven(t, r, rogue.Issue(t, "a.example.test"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := h.control.Write(make([]byte, tunnel.ProofSize)); err != nil {
		t.Fatal(err)
	}
	if app := h.closedWith(t); app.ErrorCode != tunnel.KeyRefused {
		t.Fatalf("a wrong key was closed with %v", app)
	}
	port := h.conn.LocalAddr().(*net.UDPAddr).Port
	if !lines.Contains(fmt.Sprintf("refused a tunnel from 127.0.0.1:%d: the key did not match", port)) {
		t.Fatal("the wrong key was not logged with the home's address")
	}
}

// A connection that has not proved the key holds no -max-tunnels slot, sends
// nothing that the relay acts on, and is closed at its deadline.
func TestUnprovenConnections(t *testing.T) {
	old := authWait
	authWait = time.Second
	t.Cleanup(func() { authWait = old }) // after the relay stops
	pki := testkit.New(t)
	cert := pki.Issue(t, "a.example.test")
	r, lines := startRelay(t, Config{MaxTunnels: 1})

	var silent []*home
	for range maxUnprovenPerAddr - 1 {
		h, err := dialUnproven(t, r, cert)
		if err != nil {
			t.Fatal(err)
		}
		silent = append(silent, h)
	}
	h, err := dialHome(t, r, cert)
	if err != nil {
		t.Fatal(err)
	}
	h.send(t, tunnel.Registration{Revision: 1, Names: []string{"a.example.test"}})
	if rep := h.reply(t); rep.Type != tunnel.ReplyStatus || rep.Names[0].State != tunnel.Accepted {
		t.Fatalf("a home that proved the key while others wait: %+v", rep)
	}

	early, err := dialUnproven(t, r, cert)
	if err != nil {
		t.Fatal(err)
	}
	early.send(t, tunnel.Registration{Revision: 1, Names: []string{"b.example.test"}})
	if app := early.closedWith(t); app.ErrorCode != tunnel.KeyRefused || r.HasRoute("b.example.test") {
		t.Fatalf("a registration sent before the key proof: closed with %v", app)
	}

	last, err := dialUnproven(t, r, cert)
	if err != nil {
		t.Fatal(err)
	}
	silent = append(silent, last)
	if busy, err := dialUnproven(t, r, cert); err == nil {
		if app := busy.closedWith(t); !strings.Contains(app.ErrorMessage, "busy") {
			t.Fatalf("one too many waiting connections from an address: closed with %q", app.ErrorMessage)
		}
	}

	for _, h := range silent {
		if app := h.closedWith(t); app.ErrorMessage != "no key proof within 1s" {
			t.Fatalf("a silent connection was closed with %q", app.ErrorMessage)
		}
	}
	if !lines.Contains(": no key proof within 1s") {
		t.Fatal("the silent connections were not logged")
	}
}

func TestCertificateExpiryClosesTunnel(t *testing.T) {
	pki := testkit.New(t)
	r, lines := startRelay(t, Config{Roots: pki.Roots, AllowSuffixes: []string{"example.test"}})
	h, err := dialHome(t, r, pki.IssueUntil(t, time.Now().Add(1500*time.Millisecond), "short.example.test"))
	if err != nil {
		t.Fatal(err)
	}
	h.send(t, tunnel.Registration{Revision: 1, Names: []string{"short.example.test"}})
	h.reply(t)
	if !r.HasRoute("short.example.test") {
		t.Fatal("no route")
	}
	select {
	case <-h.conn.Context().Done():
	case <-time.After(5 * time.Second):
		t.Fatal("the tunnel outlived its certificate")
	}
	testkit.Eventually(t, "the route to go", func() bool { return !r.HasRoute("short.example.test") })
	if !lines.Contains("certificate expired") {
		t.Fatal("the expiry was not logged")
	}
}

func TestNameVerification(t *testing.T) {
	elsewhere := netip.MustParseAddr("198.51.100.99")
	records := map[string][]netip.Addr{
		"good.example.test":           {here},
		"wrong.example.test":          {elsewhere},
		"_bouncer-check.wild.test":    {here},
		"apexwild.test":               {here},
		"badwild.test":                {elsewhere},
		"caa.example.test":            {here},
		"_bouncer-check.example.test": {here},
	}
	silent, err := net.ListenPacket("udp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer silent.Close()

	pki := testkit.New(t)
	cases := []struct {
		name     string
		caaFails bool
		want     string // reason substring; empty means accepted
	}{
		{"good.example.test", false, ""},
		{"*.wild.test", false, ""},
		{"*.apexwild.test", false, ""},
		{"wrong.example.test", false, "DNS for wrong.example.test does not point to this relay"},
		{"*.badwild.test", false, "DNS for _bouncer-check.badwild.test or badwild.test"},
		{"caa.example.test", true, "CAA lookup for caa.example.test failed"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := Config{
				Roots:         pki.Roots,
				AllowSuffixes: []string{"example.test", "wild.test", "apexwild.test", "badwild.test"},
				LookupIP: func(_ context.Context, host string) ([]netip.Addr, error) {
					if ips, ok := records[host]; ok {
						return ips, nil
					}
					return nil, errors.New("no such host")
				},
			}
			if tc.caaFails {
				cfg.CAAResolver = &caa.Resolver{Servers: []string{silent.LocalAddr().String()}, Timeout: 50 * time.Millisecond}
			}
			r, lines := startRelay(t, cfg)
			h, err := dialHome(t, r, pki.Issue(t, tc.name))
			if err != nil {
				t.Fatal(err)
			}
			h.send(t, tunnel.Registration{Revision: 1, Names: []string{tc.name}})
			ns := h.reply(t).Names[0]
			if tc.want == "" && ns.State != tunnel.Accepted || tc.want != "" && (ns.State != tunnel.Refused || !strings.Contains(ns.Reason, tc.want)) {
				t.Fatalf("got %+v, want %q", ns, tc.want)
			}
			if strings.Contains(tc.want, "DNS") && !lines.Contains(fmt.Sprintf("representing %s was refused because the dns entries for %s do not point to this host", tc.name, tc.name)) {
				t.Fatal("the refusal was not logged")
			}
		})
	}
}

func TestIdleVisitorIsClosed(t *testing.T) {
	pki := testkit.New(t)
	r, lines := startRelay(t, Config{Roots: pki.Roots, IdleTimeout: 200 * time.Millisecond, StatsInterval: 50 * time.Millisecond})
	h, err := dialHome(t, r, pki.Issue(t, "idle.example.test"))
	if err != nil {
		t.Fatal(err)
	}
	h.send(t, tunnel.Registration{Revision: 1, Names: []string{"idle.example.test"}})
	h.reply(t)
	go func() {
		for {
			s, err := h.conn.AcceptStream(context.Background())
			if err != nil {
				return
			}
			go func() { _, _ = io.Copy(io.Discard, s) }()
		}
	}()

	start := time.Now()
	conn, err := tls.DialWithDialer(&net.Dialer{Timeout: 5 * time.Second}, "tcp", r.TLSAddr(), &tls.Config{ServerName: "idle.example.test"})
	if err == nil {
		conn.Close()
		t.Fatal("the handshake should never complete")
	}
	if took := time.Since(start); took > 3*time.Second {
		t.Fatalf("the idle visitor was closed after %s", took)
	}
	testkit.Eventually(t, "the stats line", func() bool { return lines.Contains("stats: active=0 total_conns=1") })
	stats := strings.Count(lines.String(), "stats:")
	time.Sleep(200 * time.Millisecond)
	if n := strings.Count(lines.String(), "stats:"); n != stats {
		t.Errorf("%d more stats lines with no visitors", n-stats)
	}
	if lines.Contains("visitor ") {
		t.Error("a visitor was logged without -verbose")
	}
}

func TestConnectionsPerAddress(t *testing.T) {
	r, lines := startRelay(t, Config{MaxConnsPerAddr: 2, SNITimeout: time.Minute, Verbose: true})
	dial := func(from string) net.Conn {
		conn, err := (&net.Dialer{LocalAddr: &net.TCPAddr{IP: net.ParseIP(from)}}).Dial("tcp", r.TLSAddr())
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { conn.Close() })
		return conn
	}
	closed := func(c net.Conn) bool {
		_ = c.SetReadDeadline(time.Now().Add(200 * time.Millisecond))
		_, err := c.Read(make([]byte, 1))
		return err != nil && !errors.Is(err, os.ErrDeadlineExceeded)
	}
	first, second, third := dial("127.0.0.1"), dial("127.0.0.1"), dial("127.0.0.1")
	if closed(first) || closed(second) || !closed(third) || !lines.Contains("-max-conns-per-address reached") {
		t.Fatal("want two connections kept and the third closed")
	}
	first.Close()
	testkit.Eventually(t, "room for another", func() bool { return !closed(dial("127.0.0.1")) })
	for addr, want := range map[string]string{"203.0.113.7": "203.0.113.7/32", "::ffff:203.0.113.7": "203.0.113.7/32", "2001:db8:1:2:3::4": "2001:db8:1:2::/64"} {
		if got := visitorKey(netip.MustParseAddr(addr)).String(); got != want {
			t.Errorf("%s counts as %s, want %s", addr, got, want)
		}
	}
}

func TestSilentConnectionsTakeNoVisitorSlots(t *testing.T) {
	r, lines := startRelay(t, Config{MaxConns: 1, SNITimeout: time.Minute, Verbose: true})
	dial := func() net.Conn {
		conn, err := net.Dial("tcp", r.TLSAddr())
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { conn.Close() })
		return conn
	}
	waiting := func() int {
		r.visitorsMu.Lock()
		defer r.visitorsMu.Unlock()
		return r.peeking
	}
	var silent []net.Conn
	for range maxPeekingPerAddr {
		silent = append(silent, dial())
	}
	testkit.Eventually(t, "every silent connection to wait", func() bool { return waiting() == maxPeekingPerAddr })
	if len(r.slots) != 0 {
		t.Errorf("silent connections hold %d visitor slots", len(r.slots))
	}
	_ = silent[0].SetReadDeadline(time.Now().Add(100 * time.Millisecond))
	if _, err := silent[0].Read(make([]byte, 1)); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Errorf("a waiting connection: %v", err)
	}

	extra := dial()
	_ = extra.SetReadDeadline(time.Now().Add(5 * time.Second))
	if _, err := extra.Read(make([]byte, 1)); !errors.Is(err, syscall.ECONNRESET) {
		t.Errorf("one too many silent connections: %v, want a reset", err)
	}
	if !lines.Contains("have not sent a ClientHello") {
		t.Error("the drop was not logged")
	}
	for _, c := range silent {
		c.Close()
	}
	testkit.Eventually(t, "their places to free up", func() bool { return waiting() == 0 })

	full := make([]*addressUsage, maxPeeking/maxPeekingPerAddr)
	for i := range full {
		full[i] = &addressUsage{}
		for range maxPeekingPerAddr {
			if !r.startPeek(full[i]) {
				t.Fatal("refused below both limits")
			}
		}
	}
	if r.startPeek(&addressUsage{}) {
		t.Error("another address got in past the total")
	}
	for _, u := range full {
		for range maxPeekingPerAddr {
			r.endPeek(u)
		}
	}
}

func TestHTTPRedirect(t *testing.T) {
	client := &http.Client{CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	get := func(r *Relay, host string) *http.Response {
		req, _ := http.NewRequest("GET", "http://"+r.HTTPAddr()+"/hello?a=1", nil)
		req.Host = host
		resp, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		return resp
	}

	withSuffix, _ := startRelay(t, Config{HTTPAddr: "127.0.0.1:0", AllowSuffixes: []string{"example.test"}})
	resp := get(withSuffix, "app.example.test:80")
	if resp.StatusCode != http.StatusMovedPermanently || resp.Header.Get("Location") != "https://app.example.test/hello?a=1" {
		t.Fatalf("allowed host: %d %q", resp.StatusCode, resp.Header.Get("Location"))
	}
	if resp := get(withSuffix, "other.test"); resp.StatusCode != http.StatusNotFound {
		t.Fatalf("other host: %d", resp.StatusCode)
	}

	open, _ := startRelay(t, Config{HTTPAddr: "127.0.0.1:0"})
	if resp := get(open, "unclaimed.example.test"); resp.StatusCode != http.StatusNotFound {
		t.Fatalf("unclaimed host without -allow-suffix: %d", resp.StatusCode)
	}
	if resp := get(open, "bad_host.example.test"); resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("bad host: %d", resp.StatusCode)
	}
}

func TestTunnelMustServeANameSoon(t *testing.T) {
	old := firstMessageWait
	firstMessageWait = 500 * time.Millisecond
	t.Cleanup(func() { firstMessageWait = old }) // after the relay stops
	pki := testkit.New(t)
	r, _ := startRelay(t, Config{Roots: pki.Roots})
	for _, first := range []any{"{", tunnel.Registration{Revision: 1}} {
		h, err := dialHome(t, r, pki.Issue(t, "a.example.test"))
		if err != nil {
			t.Fatal(err)
		}
		h.send(t, first)
		h.reply(t)
		select {
		case <-h.conn.Context().Done():
		case <-time.After(5 * time.Second):
			t.Fatalf("after %v: a tunnel serving no name stayed open", first)
		}
	}

	h, err := dialHome(t, r, pki.Issue(t, "a.example.test"))
	if err != nil {
		t.Fatal(err)
	}
	h.send(t, tunnel.Registration{Revision: 1, Names: []string{"a.example.test"}})
	h.reply(t)
	time.Sleep(4 * firstMessageWait)
	if h.conn.Context().Err() != nil {
		t.Fatal("a tunnel serving a name was closed")
	}
}

func TestTunnelsPerCertificateKey(t *testing.T) {
	pki := testkit.New(t)
	r, _ := startRelay(t, Config{Roots: pki.Roots, AllowSuffixes: []string{"example.test"}})
	cert := pki.Issue(t, "a.example.test")
	for i := range maxTunnelsPerKey {
		h, err := dialHome(t, r, cert)
		if err != nil {
			t.Fatal(err)
		}
		h.send(t, tunnel.Registration{Revision: 1, Names: []string{"a.example.test"}})
		if rep := h.reply(t); rep.Type != tunnel.ReplyStatus {
			t.Fatalf("tunnel %d: %+v", i, rep)
		}
	}
	h, err := dialHome(t, r, cert)
	if err == nil {
		select {
		case <-h.conn.Context().Done():
		case <-time.After(5 * time.Second):
			t.Fatal("one more tunnel with the same key stayed open")
		}
	}
	if h, err := dialHome(t, r, pki.Issue(t, "a.example.test")); err != nil {
		t.Fatal(err)
	} else {
		h.send(t, tunnel.Registration{Revision: 1, Names: []string{"a.example.test"}})
		if rep := h.reply(t); rep.Type != tunnel.ReplyStatus {
			t.Fatalf("another key: %+v", rep)
		}
	}
}

func TestUpdateKeepsServedNamesWithoutRechecking(t *testing.T) {
	var lookups atomic.Int64
	var dnsDown atomic.Bool
	pki := testkit.New(t)
	r, _ := startRelay(t, Config{Roots: pki.Roots, AllowSuffixes: []string{"example.test"},
		LookupIP: func(context.Context, string) ([]netip.Addr, error) {
			lookups.Add(1)
			if dnsDown.Load() {
				return nil, errors.New("SERVFAIL")
			}
			return []netip.Addr{here}, nil
		}})
	h, err := dialHome(t, r, pki.Issue(t, "*.example.test"))
	if err != nil {
		t.Fatal(err)
	}
	h.send(t, tunnel.Registration{Revision: 1, Names: []string{"a.example.test"}})
	if ns := h.reply(t).Names[0]; ns.State != tunnel.Accepted {
		t.Fatalf("revision 1: %+v", ns)
	}

	dnsDown.Store(true)
	before := lookups.Load()
	h.send(t, tunnel.Registration{Revision: 2, Names: []string{"a.example.test", "b.example.test"},
		Filters: []tunnel.Filter{{ID: "x", CIDRs: []netip.Prefix{netip.MustParsePrefix("192.0.2.0/24")}}}})
	rep := h.reply(t)
	if rep.Names[0].State != tunnel.Accepted || rep.Names[1].State != tunnel.Refused {
		t.Fatalf("revision 2: %+v", rep.Names)
	}
	if !r.HasRoute("a.example.test") {
		t.Fatal("a served name was dropped when DNS failed during an update")
	}
	if got := lookups.Load() - before; got != 1 {
		t.Fatalf("%d DNS lookups for one new name", got)
	}
}

func TestHTTPRedirectLimitsHeaders(t *testing.T) {
	pki := testkit.New(t)
	r, _ := startRelay(t, Config{Roots: pki.Roots, HTTPAddr: "127.0.0.1:0", MaxConnsPerAddr: 4})
	conn, err := net.DialTimeout("tcp", r.HTTPAddr(), time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	_, _ = conn.Write([]byte("GET / HTTP/1.1\r\nHost: a.example.test\r\nX-Pad: " + strings.Repeat("a", 8192) + "\r\n\r\n"))
	buf := make([]byte, 256)
	n, _ := conn.Read(buf)
	if !strings.Contains(string(buf[:n]), "431") {
		t.Fatalf("expected 431 Request Header Fields Too Large, got %q", string(buf[:n]))
	}
}

func TestClipReasonBoundsStatusMessage(t *testing.T) {
	long := strings.Repeat("a", 1000)
	got := clipReason(long, 400)
	if len(got) != 400 || !strings.HasSuffix(got, "...") {
		t.Fatalf("clipReason returned len=%d", len(got))
	}
}
