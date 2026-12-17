package tunnel_test

import (
	"bufio"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"runtime/debug"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/caa"
	"github.com/nepthar/kelso/bouncer/relay"
	"github.com/nepthar/kelso/bouncer/testkit"
	"github.com/nepthar/kelso/bouncer/tunnel"
	"github.com/quic-go/quic-go"
)

type testRelay struct {
	*relay.Relay
	lines *testkit.Lines
	stop  func()
}

var here = netip.MustParseAddr("203.0.113.10")

// startRelay runs a relay on loopback; cfg fields left empty get test values.
// With AllowSuffixes, every name points here and has a good CAA record
// unless cfg says otherwise.
func startRelay(t *testing.T, cfg relay.Config) *testRelay {
	t.Helper()
	if cfg.TLSAddr == "" {
		cfg.TLSAddr = "127.0.0.1:0"
	}
	if cfg.QUICAddr == "" {
		cfg.QUICAddr = cfg.TLSAddr
	}
	if cfg.Key == "" {
		cfg.Key = testkit.Key
	}
	if len(cfg.AllowSuffixes) > 0 {
		cfg.PublicIPs = []netip.Addr{here}
		if cfg.LookupIP == nil {
			cfg.LookupIP = func(context.Context, string) ([]netip.Addr, error) { return []netip.Addr{here}, nil }
		}
		cfg.CAAResolver = &caa.Resolver{Servers: []string{testkit.ServeGoodCAA(t)}}
	}
	cfg.CounterInterval = 20 * time.Millisecond
	var lines *testkit.Lines
	cfg.Logger, lines = testkit.Logger(t, "relay: ")
	r, err := relay.New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		_ = r.Run(ctx)
		close(done)
	}()
	tr := &testRelay{Relay: r, lines: lines, stop: func() { cancel(); <-done }}
	t.Cleanup(tr.stop)
	return tr
}

type clientOpts struct {
	key      string // testkit.Key if empty
	names    []string
	filters  []tunnel.Filter
	checkCAA func(context.Context, string) error
}

func startClient(t *testing.T, r *testRelay, cert *atomic.Pointer[tls.Certificate], o clientOpts) *tunnel.Client {
	t.Helper()
	return startClientTo(t, r.QUICAddr(), cert, o)
}

func startClientTo(t *testing.T, relayAddr string, cert *atomic.Pointer[tls.Certificate], o clientOpts) *tunnel.Client {
	t.Helper()
	if o.checkCAA == nil {
		o.checkCAA = func(context.Context, string) error { return nil }
	}
	if o.key == "" {
		o.key = testkit.Key
	}
	logger, _ := testkit.Logger(t, "client: ")
	c, err := tunnel.New(tunnel.Config{
		Relay:       relayAddr,
		Key:         o.key,
		Certificate: func(context.Context) (*tls.Certificate, error) { return cert.Load(), nil },
		Names:       o.names,
		Filters:     o.filters,
		CheckCAA:    o.checkCAA,
		Logger:      logger,
	})
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() {
		_ = c.Run(context.Background())
		close(done)
	}()
	t.Cleanup(func() { _ = c.Close(); <-done })
	return c
}

func certPtr(c *tls.Certificate) *atomic.Pointer[tls.Certificate] {
	p := new(atomic.Pointer[tls.Certificate])
	p.Store(c)
	return p
}

// serveEcho terminates TLS on each accepted visitor and answers every line
// with "<label>|<remote address>|<line>", except "flood", which it answers
// without end.
func serveEcho(t *testing.T, ln net.Listener, label string, cert *tls.Certificate) {
	t.Helper()
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go func() {
				defer conn.Close()
				tc := tls.Server(conn, &tls.Config{Certificates: []tls.Certificate{*cert}})
				lines := bufio.NewScanner(tc)
				for lines.Scan() {
					reply := fmt.Sprintf("%s|%s|%s\n", label, conn.RemoteAddr(), lines.Text())
					if lines.Text() == "flood" {
						reply = strings.Repeat(reply, 512)
					}
					for first := true; first || lines.Text() == "flood"; first = false {
						if _, err := io.WriteString(tc, reply); err != nil {
							return
						}
					}
				}
			}()
		}
	}()
}

type visitor struct {
	conn  *tls.Conn
	lines *bufio.Scanner
}

func dialVisitor(addr, host string, roots *x509.CertPool) (*visitor, error) {
	raw, err := net.DialTimeout("tcp", addr, 5*time.Second)
	if err != nil {
		return nil, err
	}
	_ = raw.SetDeadline(time.Now().Add(5 * time.Second))
	tc := tls.Client(raw, &tls.Config{ServerName: host, RootCAs: roots})
	if err := tc.Handshake(); err != nil {
		_ = raw.Close()
		return nil, err
	}
	return &visitor{tc, bufio.NewScanner(tc)}, nil
}

func (v *visitor) say(msg string) (string, error) {
	_ = v.conn.SetDeadline(time.Now().Add(5 * time.Second))
	if _, err := fmt.Fprintln(v.conn, msg); err != nil {
		return "", err
	}
	if !v.lines.Scan() {
		return "", errors.Join(errors.New("no reply"), v.lines.Err())
	}
	return v.lines.Text(), nil
}

func (v *visitor) expectClosed(t *testing.T) {
	t.Helper()
	_ = v.conn.SetReadDeadline(time.Now().Add(5 * time.Second))
	if _, err := v.conn.Read(make([]byte, 1)); err == nil || errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("expected relay to close the open connection, got %v", err)
	}
}

// visit makes one round trip and returns the reply and the visitor's address.
func visit(addr, host string, roots *x509.CertPool) (string, string, error) {
	v, err := dialVisitor(addr, host, roots)
	if err != nil {
		return "", "", err
	}
	defer v.conn.Close()
	reply, err := v.say("hello")
	return reply, v.conn.LocalAddr().String(), err
}

func nameState(c *tunnel.Client, name string) tunnel.NameState {
	for _, ns := range c.Status().Names {
		if ns.Name == name {
			return ns
		}
	}
	return tunnel.NameState{}
}

func TestVisitorAddress(t *testing.T) {
	for _, addr := range []string{"127.0.0.1:0", "[::1]:0"} {
		t.Run(addr, func(t *testing.T) {
			if ln, err := net.Listen("tcp", addr); err != nil {
				t.Skipf("no %s: %v", addr, err)
			} else {
				_ = ln.Close()
			}
			pki := testkit.New(t)
			cert := pki.Issue(t, "app.example.test")
			r := startRelay(t, relay.Config{TLSAddr: addr, Roots: pki.Roots})
			c := startClient(t, r, certPtr(cert), clientOpts{names: []string{"app.example.test"}})
			serveEcho(t, c, "home", cert)
			testkit.Eventually(t, "the route", func() bool { return r.HasRoute("app.example.test") })

			reply, local, err := visit(r.TLSAddr(), "app.example.test", pki.Roots)
			if err != nil {
				t.Fatal(err)
			}
			if want := "home|" + local + "|hello"; reply != want {
				t.Fatalf("got %q, want %q", reply, want)
			}
		})
	}
}

func TestFiltersApplyBeforeFirstForwardAndCount(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "*.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	c := startClient(t, r, certPtr(cert), clientOpts{
		names: []string{"a.example.test", "b.example.test"},
		filters: []tunnel.Filter{
			{ID: "loopback-a", CIDRs: []netip.Prefix{netip.MustParsePrefix("127.0.0.0/8")}, Names: []string{"a.example.test"}},
			{ID: "elsewhere", CIDRs: []netip.Prefix{netip.MustParsePrefix("192.0.2.0/24")}},
		},
	})
	var accepted atomic.Int64
	go func() {
		for {
			conn, err := c.Accept()
			if err != nil {
				return
			}
			accepted.Add(1)
			go func() {
				defer conn.Close()
				tc := tls.Server(conn, &tls.Config{Certificates: []tls.Certificate{*cert}})
				lines := bufio.NewScanner(tc)
				for lines.Scan() {
					fmt.Fprintf(tc, "ok|%s\n", lines.Text())
				}
			}()
		}
	}()
	testkit.Eventually(t, "the route", func() bool { return r.HasRoute("a.example.test") })

	if _, _, err := visit(r.TLSAddr(), "a.example.test", pki.Roots); err == nil {
		t.Fatal("a filtered visitor got through")
	}
	if accepted.Load() != 0 {
		t.Fatal("a filtered visitor reached home")
	}
	if reply, _, err := visit(r.TLSAddr(), "b.example.test", pki.Roots); err != nil || reply != "ok|hello" {
		t.Fatalf("unfiltered name: %q, %v", reply, err)
	}
	testkit.Eventually(t, "counters", func() bool {
		got := c.Status().Counters
		return got.Connections == 1 && got.Active == 0 && got.BytesIn > 0 && got.BytesOut > 0 &&
			got.Filtered["loopback-a"] == 1 && got.Filtered["elsewhere"] == 0
	})
}

func TestFilterExpires(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "app.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	c := startClient(t, r, certPtr(cert), clientOpts{
		names:   []string{"app.example.test"},
		filters: []tunnel.Filter{{ID: "brief", ExpiresIn: 1}},
	})
	serveEcho(t, c, "home", cert)
	testkit.Eventually(t, "the route", func() bool { return r.HasRoute("app.example.test") })

	if _, _, err := visit(r.TLSAddr(), "app.example.test", pki.Roots); err == nil {
		t.Fatal("the filter did not apply")
	}
	time.Sleep(1100 * time.Millisecond)
	if _, _, err := visit(r.TLSAddr(), "app.example.test", pki.Roots); err != nil {
		t.Fatalf("the filter did not expire: %v", err)
	}
}

func TestUpdatesDoNotRedial(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "*.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	c := startClient(t, r, certPtr(cert), clientOpts{names: []string{"a.example.test"}})
	serveEcho(t, c, "home", cert)
	testkit.Eventually(t, "a", func() bool { return c.Status().Connected && nameState(c, "a.example.test").State == tunnel.Accepted })
	since := c.Status().ConnectedSince

	if err := c.Set([]string{"a.example.test", "B.example.test."}, nil); err != nil {
		t.Fatal(err)
	}
	testkit.Eventually(t, "b", func() bool { return r.HasRoute("b.example.test") })
	v, err := dialVisitor(r.TLSAddr(), "b.example.test", pki.Roots)
	if err != nil {
		t.Fatal(err)
	}
	defer v.conn.Close()
	both := []string{"a.example.test", "b.example.test"}
	if err := c.Set(both, []tunnel.Filter{{ID: "all-b", Names: []string{"b.example.test"}}}); err != nil {
		t.Fatal(err)
	}
	testkit.Eventually(t, "the filter revision", func() bool {
		s := c.Status()
		return s.AppliedRevision == s.Revision && s.Counters.Filtered != nil
	})
	if _, _, err := visit(r.TLSAddr(), "b.example.test", pki.Roots); err == nil {
		t.Fatal("the new filter did not apply")
	}
	if _, _, err := visit(r.TLSAddr(), "a.example.test", pki.Roots); err != nil {
		t.Fatalf("a filter for b affected a: %v", err)
	}
	v.expectClosed(t)
	testkit.Eventually(t, "both filter drops", func() bool { return c.Status().Counters.Filtered["all-b"] == 2 })
	if got := c.Status().ConnectedSince; !got.Equal(since) {
		t.Fatalf("the client redialed: connected since %v, then %v", since, got)
	}

	if err := c.Set(both, []tunnel.Filter{{ID: "bad", Names: []string{"not a name"}}}); err == nil {
		t.Fatal("an invalid filter was accepted")
	}
}

func TestRelayRestartRebuildsNamesAndFilters(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "*.example.test")
	first := startRelay(t, relay.Config{})
	addr := first.TLSAddr()
	c := startClient(t, first, certPtr(cert), clientOpts{
		names:   []string{"a.example.test", "b.example.test"},
		filters: []tunnel.Filter{{ID: "block-a", Names: []string{"a.example.test"}, ExpiresIn: 3600}},
	})
	serveEcho(t, c, "home", cert)
	testkit.Eventually(t, "the first relay's route", func() bool { return first.HasRoute("b.example.test") })

	first.stop()
	testkit.Eventually(t, "the client to notice", func() bool { return !c.Status().Connected })
	second := startRelay(t, relay.Config{TLSAddr: addr, QUICAddr: first.QUICAddr()})

	testkit.Eventually(t, "the second relay's route", func() bool { return second.HasRoute("b.example.test") })
	if reply, _, err := visit(addr, "b.example.test", pki.Roots); err != nil || !strings.HasPrefix(reply, "home|") {
		t.Fatalf("after restart: %q, %v", reply, err)
	}
	if _, _, err := visit(addr, "a.example.test", pki.Roots); err == nil {
		t.Fatal("the filter was not rebuilt after the relay restarted")
	}
	if s := c.Status(); !s.Connected || s.Error != "" {
		t.Fatalf("status after restart: %+v", s)
	}
}

func TestNewestTunnelWins(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "app.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	opts := clientOpts{names: []string{"app.example.test"}}
	older := startClient(t, r, certPtr(cert), opts)
	serveEcho(t, older, "older", cert)
	testkit.Eventually(t, "the older tunnel", func() bool { return nameState(older, "app.example.test").State == tunnel.Accepted })

	newer := startClient(t, r, certPtr(cert), opts)
	serveEcho(t, newer, "newer", cert)
	testkit.Eventually(t, "the takeover", func() bool { return nameState(older, "app.example.test").State == tunnel.Taken })
	if reply, _, err := visit(r.TLSAddr(), "app.example.test", pki.Roots); err != nil || !strings.HasPrefix(reply, "newer|") {
		t.Fatalf("got %q, %v; want the newer tunnel", reply, err)
	}

	_ = newer.Close()
	testkit.Eventually(t, "the older tunnel to get the name back", func() bool { return nameState(older, "app.example.test").State == tunnel.Accepted })
	if reply, _, err := visit(r.TLSAddr(), "app.example.test", pki.Roots); err != nil || !strings.HasPrefix(reply, "older|") {
		t.Fatalf("got %q, %v; want the older tunnel", reply, err)
	}
}

func TestRefusedNames(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "a.example.test", "caa.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots, AllowSuffixes: []string{"example.test"}})
	c := startClient(t, r, certPtr(cert), clientOpts{
		names: []string{"a.example.test", "uncovered.example.test", "caa.example.test", "other.test"},
		checkCAA: func(_ context.Context, name string) error {
			if name == "caa.example.test" {
				return errors.New("no CAA record")
			}
			return nil
		},
	})
	testkit.Eventually(t, "the relay's answer", func() bool { return nameState(c, "a.example.test").State == tunnel.Accepted })

	want := map[string]string{
		"uncovered.example.test": "does not cover uncovered.example.test",
		"caa.example.test":       "no CAA record",
		"other.test":             "does not cover other.test",
	}
	for name, reason := range want {
		if ns := nameState(c, name); ns.State != tunnel.Refused || !strings.Contains(ns.Reason, reason) {
			t.Errorf("%s: %+v, want refused with %q", name, ns, reason)
		}
		if r.HasRoute(name) {
			t.Errorf("%s was registered", name)
		}
	}
}

// A renewal during a passing DNS failure leaves one name refused on the new
// tunnel; it must come back without a redial once DNS recovers.
func TestRelayRefusalsAreCheckedAgain(t *testing.T) {
	tunnel.SetCAARecheck(t, 100*time.Millisecond)
	var dnsDown atomic.Bool
	pki := testkit.New(t)
	cert := certPtr(pki.Issue(t, "a.example.test", "b.example.test"))
	r := startRelay(t, relay.Config{Roots: pki.Roots, AllowSuffixes: []string{"example.test"},
		LookupIP: func(_ context.Context, host string) ([]netip.Addr, error) {
			if host == "b.example.test" && dnsDown.Load() {
				return nil, errors.New("SERVFAIL")
			}
			return []netip.Addr{here}, nil
		}})
	c := startClient(t, r, cert, clientOpts{names: []string{"a.example.test", "b.example.test"}})
	testkit.Eventually(t, "both names", func() bool {
		return c.Status().Connected && nameState(c, "a.example.test").State == tunnel.Accepted && nameState(c, "b.example.test").State == tunnel.Accepted
	})

	since := c.Status().ConnectedSince
	dnsDown.Store(true)
	cert.Store(pki.Issue(t, "a.example.test", "b.example.test"))
	c.CertificateChanged()
	testkit.Eventually(t, "b refused on the new tunnel", func() bool {
		return c.Status().ConnectedSince.After(since) && nameState(c, "b.example.test").State == tunnel.Refused
	})

	since = c.Status().ConnectedSince
	dnsDown.Store(false)
	testkit.Eventually(t, "b back", func() bool { return nameState(c, "b.example.test").State == tunnel.Accepted })
	testkit.Eventually(t, "the revisions to settle", func() bool { s := c.Status(); return s.AppliedRevision == s.Revision })
	if s := c.Status(); !s.ConnectedSince.Equal(since) || nameState(c, "a.example.test").State != tunnel.Accepted {
		t.Fatalf("after DNS recovered: %+v", s)
	}
}

func TestRenewedCertificateKeepsVisitors(t *testing.T) {
	pki := testkit.New(t)
	cert := certPtr(pki.Issue(t, "app.example.test"))
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	c := startClient(t, r, cert, clientOpts{names: []string{"app.example.test"}})
	serveEcho(t, c, "home", cert.Load())
	testkit.Eventually(t, "the route", func() bool { return r.HasRoute("app.example.test") })
	since := c.Status().ConnectedSince

	v, err := dialVisitor(r.TLSAddr(), "app.example.test", pki.Roots)
	if err != nil {
		t.Fatal(err)
	}
	defer v.conn.Close()
	if _, err := v.say("before"); err != nil {
		t.Fatal(err)
	}

	cert.Store(pki.Issue(t, "app.example.test"))
	c.CertificateChanged()
	testkit.Eventually(t, "the new tunnel", func() bool { return c.Status().ConnectedSince.After(since) })

	if reply, err := v.say("after"); err != nil || !strings.HasSuffix(reply, "|after") {
		t.Fatalf("the established visitor broke: %q, %v", reply, err)
	}
	if _, _, err := visit(r.TLSAddr(), "app.example.test", pki.Roots); err != nil {
		t.Fatalf("a new visitor: %v", err)
	}

	// The replaced tunnel is told its name was taken; that must not show.
	for range 5 {
		since := c.Status().ConnectedSince
		cert.Store(pki.Issue(t, "app.example.test"))
		c.CertificateChanged()
		testkit.Eventually(t, "the new tunnel", func() bool { return c.Status().ConnectedSince.After(since) })
		time.Sleep(300 * time.Millisecond)
		if ns := nameState(c, "app.example.test"); ns.State != tunnel.Accepted {
			t.Fatalf("after a renewal: %+v", ns)
		}
	}
	if err := c.Set([]string{"app.example.test"}, []tunnel.Filter{{ID: "block"}}); err != nil {
		t.Fatal(err)
	}
	v.expectClosed(t)
}

func TestUpdatesDuringRenewalReachTheNewTunnel(t *testing.T) {
	pki := testkit.New(t)
	cert := certPtr(pki.Issue(t, "app.example.test"))
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	c := startClient(t, r, cert, clientOpts{names: []string{"app.example.test"}})
	serveEcho(t, c, "home", cert.Load())
	testkit.Eventually(t, "the route", func() bool { return r.HasRoute("app.example.test") })

	block := []tunnel.Filter{{ID: "loopback", CIDRs: []netip.Prefix{netip.MustParsePrefix("127.0.0.0/8")}}}
	for i := range 6 {
		since := c.Status().ConnectedSince
		cert.Store(pki.Issue(t, "app.example.test"))
		c.CertificateChanged()
		time.Sleep(time.Duration(i) * 10 * time.Millisecond)
		filters := block
		if i%2 == 1 {
			filters = nil
		}
		if err := c.Set([]string{"app.example.test"}, filters); err != nil {
			t.Fatal(err)
		}
		testkit.Eventually(t, "the new tunnel", func() bool { return c.Status().ConnectedSince.After(since) })
		testkit.Eventually(t, "the update applied", func() bool {
			_, _, err := visit(r.TLSAddr(), "app.example.test", pki.Roots)
			return (err != nil) == (filters != nil) && nameState(c, "app.example.test").State == tunnel.Accepted
		})
	}
}

func TestStalledVisitorsDoNotStopOthers(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "stall.example.test")
	const stalls = 60
	r := startRelay(t, relay.Config{Roots: pki.Roots, MaxConnsPerAddr: stalls + 1})
	c := startClient(t, r, certPtr(cert), clientOpts{names: []string{"stall.example.test"}})
	serveEcho(t, c, "home", cert)
	testkit.Eventually(t, "the route", func() bool { return r.HasRoute("stall.example.test") })
	for range stalls {
		v, err := dialVisitor(r.TLSAddr(), "stall.example.test", pki.Roots)
		if err != nil {
			t.Fatal(err)
		}
		defer v.conn.Close()
		if err := v.conn.NetConn().(*net.TCPConn).SetReadBuffer(16 << 10); err != nil {
			t.Fatal(err)
		}
		fmt.Fprintln(v.conn, "flood") // and never read
	}
	testkit.Eventually(t, "the reaper to relieve tunnel pressure", func() bool {
		counts := c.Status().Counters
		return counts.Connections == stalls && counts.Active == 56
	})
	if reply, _, err := visit(r.TLSAddr(), "stall.example.test", pki.Roots); err != nil || !strings.HasSuffix(reply, "|hello") {
		t.Fatalf("a visitor got %q, %v while other visitors stopped reading", reply, err)
	}
}

func TestFloodClosesTheRelayToNewVisitors(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "flood.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots, MaxConns: 1})
	c := startClient(t, r, certPtr(cert), clientOpts{names: []string{"flood.example.test"}})
	serveEcho(t, c, "home", cert)
	testkit.Eventually(t, "the route", func() bool { return r.HasRoute("flood.example.test") })
	open, err := dialVisitor(r.TLSAddr(), "flood.example.test", pki.Roots)
	if err != nil {
		t.Fatal(err)
	}
	if !c.Status().ClosedUntil.IsZero() {
		t.Error("closed before the flood")
	}
	testkit.Eventually(t, "the home to hear of it", func() bool {
		if _, _, err := visit(r.TLSAddr(), "flood.example.test", pki.Roots); err == nil {
			t.Error("a second visitor got in")
		}
		return !c.Status().ClosedUntil.IsZero()
	})
	if left := time.Until(c.Status().ClosedUntil); left < 4*time.Minute || left > 5*time.Minute+time.Second {
		t.Errorf("closed for %s", left)
	}
	if got, err := open.say("still here"); err != nil || !strings.Contains(got, "still here") {
		t.Errorf("the open visitor got %q, %v", got, err)
	}
	open.conn.Close()
	time.Sleep(100 * time.Millisecond)
	if _, _, err := visit(r.TLSAddr(), "flood.example.test", pki.Roots); err == nil {
		t.Error("a new visitor got in once there was room")
	}
}

func TestClosingDeliversWhatWasWritten(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "close.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	c := startClient(t, r, certPtr(cert), clientOpts{names: []string{"close.example.test"}})
	const size = 300 << 10
	go func() {
		for {
			conn, err := c.Accept()
			if err != nil {
				return
			}
			go func() {
				tc := tls.Server(conn, &tls.Config{Certificates: []tls.Certificate{*cert}})
				_, _ = tc.Write(make([]byte, size))
				_ = tc.Close()
			}()
		}
	}()
	testkit.Eventually(t, "the route", func() bool { return r.HasRoute("close.example.test") })
	for range 30 {
		conn, err := tls.Dial("tcp", r.TLSAddr(), &tls.Config{ServerName: "close.example.test", RootCAs: pki.Roots})
		if err != nil {
			t.Fatal(err)
		}
		got, err := io.ReadAll(conn)
		_ = conn.Close()
		if len(got) != size || err != nil {
			t.Fatalf("got %d of %d bytes: %v", len(got), size, err)
		}
	}
}

func TestCAAPassesAreCheckedAgain(t *testing.T) {
	tunnel.SetCAARecheck(t, 50*time.Millisecond)
	pki := testkit.New(t)
	cert := pki.Issue(t, "caa.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	var weakened atomic.Bool
	c := startClient(t, r, certPtr(cert), clientOpts{
		names: []string{"caa.example.test"},
		checkCAA: func(context.Context, string) error {
			if weakened.Load() {
				return errors.New("another CA may issue")
			}
			return nil
		},
	})
	testkit.Eventually(t, "the route", func() bool { return r.HasRoute("caa.example.test") })
	weakened.Store(true)
	testkit.Eventually(t, "the name withdrawn", func() bool {
		return !r.HasRoute("caa.example.test") && nameState(c, "caa.example.test").State == tunnel.Refused
	})
}

func TestCAAChecksRunBeforeDialing(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "*.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	names := []string{"a.example.test", "b.example.test", "c.example.test"}
	var checked atomic.Int64
	var early atomic.Bool
	logger, _ := testkit.Logger(t, "client: ")
	c, err := tunnel.New(tunnel.Config{
		Relay: r.QUICAddr(),
		Key:   testkit.Key,
		Certificate: func(context.Context) (*tls.Certificate, error) {
			if checked.Load() < int64(len(names)) {
				early.Store(true)
			}
			return cert, nil
		},
		Names: names,
		CheckCAA: func(context.Context, string) error {
			time.Sleep(300 * time.Millisecond)
			checked.Add(1)
			return nil
		},
		Logger: logger,
	})
	if err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { _ = c.Run(ctx); close(done) }()
	t.Cleanup(func() { cancel(); <-done })
	testkit.Eventually(t, "the routes", func() bool { return r.HasRoute("c.example.test") })
	if early.Load() {
		t.Fatal("the client dialed before its CAA checks finished, and the relay waits only briefly for a registration")
	}
	if took := time.Since(start); took > 800*time.Millisecond {
		t.Fatalf("three 300ms CAA checks took %s; they should run at once", took)
	}

	if err := c.Set(names, []tunnel.Filter{{ID: "x", Names: []string{"a.example.test"}}}); err != nil {
		t.Fatal(err)
	}
	testkit.Eventually(t, "the filter", func() bool {
		s := c.Status()
		return s.AppliedRevision == s.Revision && s.Counters.Filtered != nil
	})
	if got := checked.Load(); got != int64(len(names)) {
		t.Fatalf("%d CAA checks; a filter update must not recheck names", got)
	}
}

// The relay closes a tunnel that registers nothing, which here a relay
// restart stands in for, so it ends before the session's own recheck.
func TestCAARefusalsAreCheckedAgainOnANewTunnel(t *testing.T) {
	pki := testkit.New(t)
	cert := pki.Issue(t, "caa.example.test")
	first := startRelay(t, relay.Config{})
	var checks atomic.Int64
	c := startClient(t, first, certPtr(cert), clientOpts{
		names: []string{"caa.example.test"},
		checkCAA: func(context.Context, string) error {
			if checks.Add(1) == 1 {
				return errors.New("no CAA record")
			}
			return nil
		},
	})
	testkit.Eventually(t, "the refusal", func() bool { return c.Status().Connected && checks.Load() == 1 })
	first.stop()
	testkit.Eventually(t, "the client to notice", func() bool { return !c.Status().Connected })
	second := startRelay(t, relay.Config{TLSAddr: first.TLSAddr(), QUICAddr: first.QUICAddr()})
	testkit.Eventually(t, "the fixed name's route", func() bool { return second.HasRoute("caa.example.test") })
}

func TestCAARecheckDoesNotAdvanceRevision(t *testing.T) {
	tunnel.SetCAARecheck(t, 50*time.Millisecond)
	pki := testkit.New(t)
	cert := pki.Issue(t, "a.example.test", "caa.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	var rechecks atomic.Int64
	c := startClient(t, r, certPtr(cert), clientOpts{
		names: []string{"a.example.test", "caa.example.test"},
		checkCAA: func(_ context.Context, name string) error {
			if name == "caa.example.test" {
				rechecks.Add(1)
				return errors.New("no CAA record")
			}
			return nil
		},
	})
	testkit.Eventually(t, "the route", func() bool { return r.HasRoute("a.example.test") })
	testkit.Eventually(t, "a few rechecks", func() bool { return rechecks.Load() >= 4 })
	if s := c.Status(); s.Revision != s.AppliedRevision {
		t.Fatalf("revision %d, applied %d: a recheck that sent nothing advanced the revision", s.Revision, s.AppliedRevision)
	}
	if ns := nameState(c, "caa.example.test"); ns.State != tunnel.Refused {
		t.Fatalf("caa.example.test: %+v", ns)
	}
}

// quic-go leaves a socket it was given to whoever made it.
func TestEndedAndRefusedTunnelsCloseTheirSockets(t *testing.T) {
	defer debug.SetGCPercent(debug.SetGCPercent(-1)) // a collection would close them
	open := func() int {
		fds, err := os.ReadDir("/dev/fd")
		if err != nil {
			t.Skip(err)
		}
		return len(fds)
	}
	pki := testkit.New(t)
	cert := pki.Issue(t, "*.example.test")
	r := startRelay(t, relay.Config{Roots: pki.Roots})
	logger, _ := testkit.Logger(t, "client: ")
	run := func(key string, ended func(tunnel.Status) bool) {
		c, err := tunnel.New(tunnel.Config{
			Relay: r.QUICAddr(), Key: key, Names: []string{"a.example.test"}, Logger: logger,
			Certificate: func(context.Context) (*tls.Certificate, error) { return cert, nil },
			CheckCAA:    func(context.Context, string) error { return nil },
		})
		if err != nil {
			t.Fatal(err)
		}
		done := make(chan struct{})
		go func() { _ = c.Run(context.Background()); close(done) }()
		testkit.Eventually(t, "the tunnel's outcome", func() bool { return ended(c.Status()) })
		_ = c.Close()
		<-done
	}
	connected := func(s tunnel.Status) bool { return s.Connected }
	refused := func(s tunnel.Status) bool { return s.Error != "" }
	run(testkit.Key, connected)
	before := open()
	for range 5 {
		run(testkit.Key, connected)
		run(strings.Repeat("0", 64), refused)
	}
	testkit.Eventually(t, "the sockets of 10 tunnels to close", func() bool { return open() <= before+2 })
}

func TestRegistrationRejectsOverflowExpiresIn(t *testing.T) {
	reg := tunnel.Registration{
		Revision: 1,
		Filters:  []tunnel.Filter{{ID: "f1", ExpiresIn: 1 << 60}},
	}
	if err := reg.Validate(); err == nil {
		t.Fatal("expected huge ExpiresIn to be rejected")
	}
}

// fakeRelay accepts tunnels and hands each one's control stream to serve.
func fakeRelay(t *testing.T, serve func(conn *quic.Conn, control *quic.Stream)) string {
	t.Helper()
	ln, err := quic.ListenAddr("127.0.0.1:0", &tls.Config{
		Certificates: []tls.Certificate{*testkit.New(t).Issue(t, "relay.test")},
		NextProtos:   []string{tunnel.ALPN},
	}, tunnel.QUICConfig(1))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	go func() {
		for {
			conn, err := ln.Accept(context.Background())
			if err != nil {
				return
			}
			go func() {
				control, err := conn.AcceptStream(context.Background())
				if err != nil {
					return
				}
				serve(conn, control)
			}()
		}
	}()
	return ln.Addr().String()
}

func TestWrongKey(t *testing.T) {
	pki := testkit.New(t)
	cert := certPtr(pki.Issue(t, "app.example.test"))
	opts := clientOpts{names: []string{"app.example.test"}}

	t.Run("the relay refuses the home", func(t *testing.T) {
		r := startRelay(t, relay.Config{})
		wrong := "wrong-key-" + strings.Repeat("w", 32)
		c := startClientTo(t, r.QUICAddr(), cert, clientOpts{key: wrong, names: opts.names})
		testkit.Eventually(t, "the refusal", func() bool { return strings.Contains(c.Status().Error, "the relay refused the key") })
		testkit.Eventually(t, "the relay's log", func() bool { return r.lines.Contains(": the key did not match") })
		if r.HasRoute("app.example.test") || c.Status().Connected {
			t.Fatal("a home with the wrong key registered a name")
		}
		if r.lines.Contains(wrong) || r.lines.Contains(testkit.Key) {
			t.Fatal("the relay logged a key")
		}
	})

	t.Run("the relay cannot prove the key", func(t *testing.T) {
		var got atomic.Int64
		addr := fakeRelay(t, func(conn *quic.Conn, control *quic.Stream) {
			n, _ := io.ReadFull(control, make([]byte, tunnel.ProofSize))
			got.Add(int64(n))
			proof, _ := tunnel.Proof("another-key-"+strings.Repeat("a", 32), tunnel.RelaySide, conn.ConnectionState().TLS)
			_, _ = control.Write(proof)
			rest, _ := io.Copy(io.Discard, control)
			got.Add(rest)
		})
		c := startClientTo(t, addr, cert, opts)
		testkit.Eventually(t, "the refusal", func() bool {
			return strings.Contains(c.Status().Error, "the relay could not prove it knows the key")
		})
		time.Sleep(100 * time.Millisecond)
		if n := got.Load(); n != tunnel.ProofSize {
			t.Fatalf("the home sent %d bytes to a relay without the key, not only its %d byte proof", n, tunnel.ProofSize)
		}
	})

	// A man in the middle who terminates TLS with each side and passes the
	// proofs on: the proofs are bound to the TLS session they were made in.
	t.Run("a man in the middle", func(t *testing.T) {
		r := startRelay(t, relay.Config{})
		addr := fakeRelay(t, func(conn *quic.Conn, control *quic.Stream) {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			udp, err := net.ListenPacket("udp4", "127.0.0.1:0") // as in relay's dialUnproven
			if err != nil {
				_ = conn.CloseWithError(1, err.Error())
				return
			}
			defer udp.Close()
			to, _ := net.ResolveUDPAddr("udp4", r.QUICAddr())
			up, err := quic.Dial(ctx, udp, to, &tls.Config{InsecureSkipVerify: true, NextProtos: []string{tunnel.ALPN}}, nil)
			if err != nil {
				_ = conn.CloseWithError(1, err.Error())
				return
			}
			upControl, err := up.OpenStreamSync(ctx)
			if err != nil {
				_ = conn.CloseWithError(1, err.Error())
				return
			}
			go func() { _, _ = io.Copy(upControl, control) }()
			_, err = io.Copy(control, upControl)
			var app *quic.ApplicationError
			if errors.As(err, &app) {
				_ = conn.CloseWithError(app.ErrorCode, app.ErrorMessage)
			}
		})
		c := startClientTo(t, addr, cert, opts)
		testkit.Eventually(t, "the relay to refuse the relayed proof", func() bool { return r.lines.Contains(": the key did not match") })
		testkit.Eventually(t, "the home to hear", func() bool { return strings.Contains(c.Status().Error, "the relay refused the key") })
		if r.HasRoute("app.example.test") || c.Status().Connected {
			t.Fatal("a man in the middle passed the proofs on")
		}
	})
}
