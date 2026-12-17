package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/caddyserver/certmagic"
	"github.com/miekg/dns"
	"github.com/nepthar/kelso/bouncer/caa"
	"github.com/nepthar/kelso/bouncer/relay"
	"github.com/nepthar/kelso/bouncer/testkit"
)

const (
	serverName  = "k3xq7mzv2dwp8tq4nb6yhc5rja.example.com"
	testIssuer  = "test-ca.example"
	testAccount = "https://ca.example/acme/acct/7"
	relayKey    = "test-relay-key-0123456789abcdef0123"
	goodCAA     = testIssuer + "; validationmethods=dns-01; accounturi=" + testAccount
)

// ways is a frontend whose certificates come from a test CA, with a real
// relay on loopback and a DNS server answering CAA queries from caa.
type ways struct {
	*harness
	pki      *testkit.PKI
	ctx      context.Context
	resolver *caa.Resolver
	quic     string
	relay    *relay.Relay
	relayLog *testkit.Lines
	stopRay  func()

	mu  sync.Mutex
	caa map[string][]string // CAA issue values by name
}

func newWays(t *testing.T, records map[string][]string, change ...func(*Frontend)) *ways {
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	w := &ways{pki: testkit.New(t), ctx: ctx, caa: records}
	w.resolver = w.serveCAA(t)
	ca := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/directory" {
			rw.Header().Set("Content-Type", "application/json")
			io.WriteString(rw, `{"meta": {"caaIdentities": ["`+testIssuer+`"]}}`)
			return
		}
		http.Error(rw, "this CA issues nothing", http.StatusInternalServerError)
	}))
	t.Cleanup(ca.Close)
	storage := t.TempDir()
	issuer := (&certmagic.ACMEIssuer{CA: ca.URL + "/directory"}).IssuerKey()
	users := filepath.Join(storage, "acme", certmagic.StorageKeys.Safe(issuer), "users", "ops@example.com")
	os.MkdirAll(users, 0o700)
	os.WriteFile(filepath.Join(users, "ops.json"), []byte(`{"location": "`+testAccount+`"}`), 0o600)
	before := filepath.Join(filepath.Dir(users), "before@example.com") // the email it had earlier
	os.MkdirAll(before, 0o700)
	os.WriteFile(filepath.Join(before, "before.json"), []byte(`{"location": "https://ca.example/acme/acct/1"}`), 0o600)
	w.harness = newHarness(t, append([]func(*Frontend){func(f *Frontend) {
		f.tunnels.resolver, f.tunnels.every = w.resolver, 20*time.Millisecond
		f.tunnels.log, _ = testkit.Logger(t, "relay client: ")
		f.certs.start(ctx, acmeSettings{domain: "example.com", email: "ops@example.com", ca: ca.URL + "/directory", dnsToken: "test-token", storage: storage})
	}}, change...)...)
	for _, name := range []string{"example.com", "*.example.com", "*.b.example.com"} {
		w.issue(time.Now().Add(24*time.Hour), name)
	}
	w.startRelay("127.0.0.1:0")
	return w
}

func (w *ways) issue(notAfter time.Time, name string) {
	w.t.Helper()
	if _, err := w.f.certs.magic.CacheUnmanagedTLSCertificate(w.ctx, *w.pki.IssueUntil(w.t, notAfter, name), nil); err != nil {
		w.t.Fatal(err)
	}
}

func (w *ways) serveCAA(t *testing.T) *caa.Resolver {
	handler := dns.HandlerFunc(func(rw dns.ResponseWriter, req *dns.Msg) {
		m := new(dns.Msg)
		m.SetReply(req)
		q := req.Question[0]
		w.mu.Lock()
		values := w.caa[strings.TrimSuffix(q.Name, ".")]
		w.mu.Unlock()
		for _, v := range values {
			rr, err := dns.NewRR(q.Name + " 300 IN CAA 0 issue " + strconv.Quote(v))
			if err != nil {
				t.Error(err)
			}
			m.Answer = append(m.Answer, rr)
		}
		rw.WriteMsg(m)
	})
	pc, err := net.ListenPacket("udp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	s := &dns.Server{PacketConn: pc, Handler: handler}
	started := make(chan struct{})
	s.NotifyStartedFunc = func() { close(started) }
	go s.ActivateAndServe()
	<-started
	t.Cleanup(func() { s.Shutdown() })
	return &caa.Resolver{Servers: []string{pc.LocalAddr().String()}, Timeout: time.Second}
}

// startRelay runs a relay that checks certificates, DNS and CAA as in
// production, unless a change says otherwise.
func (w *ways) startRelay(quic string, change ...func(*relay.Config)) {
	w.t.Helper()
	logger, lines := testkit.Logger(w.t, "relay: ")
	cfg := relay.Config{
		TLSAddr: "127.0.0.1:0", QUICAddr: quic, Key: relayKey, Roots: w.pki.Roots,
		AllowSuffixes: []string{"example.com"},
		PublicIPs:     []netip.Addr{netip.MustParseAddr("127.0.0.1")},
		LookupIP: func(context.Context, string) ([]netip.Addr, error) {
			return []netip.Addr{netip.MustParseAddr("127.0.0.1")}, nil
		},
		CAAResolver:     w.resolver,
		CounterInterval: 20 * time.Millisecond, Logger: logger,
	}
	for _, ch := range change {
		ch(&cfg)
	}
	r, err := relay.New(cfg)
	if err != nil {
		w.t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		r.Run(ctx)
		close(done)
	}()
	w.relay, w.relayLog, w.quic = r, lines, r.QUICAddr()
	w.stopRay = func() { cancel(); <-done }
	w.t.Cleanup(w.stopRay)
}

// doc is the baseline config with the relay, and Internet on for hosts.
func (w *ways) doc(hosts ...string) configDoc {
	doc := w.baseline(hostDoc{Host: "example.com", App: "apex", Upstream: w.echo.url.String()},
		hostDoc{Host: "a.b.example.com", App: "nested", Upstream: w.echo.url.String()})
	doc.Relay = &relayDoc{Address: w.quic, Key: relayKey}
	for i := range doc.Hosts {
		doc.Hosts[i].Internet = slices.Contains(hosts, doc.Hosts[i].Host)
	}
	return doc
}

// throughRelay sends visitors to the relay, as public DNS would; sni, when
// given, replaces the URL's host as the TLS server name.
func (w *ways) throughRelay(h2 bool, sni string) *http.Client {
	addr := w.relay.TLSAddr()
	tr := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "tcp", addr)
		},
		TLSClientConfig:   &tls.Config{RootCAs: w.pki.Roots, ServerName: sni},
		ForceAttemptHTTP2: h2,
	}
	if !h2 {
		tr.TLSNextProto = map[string]func(string, *tls.Conn) http.RoundTripper{}
	}
	return &http.Client{Transport: tr, Timeout: 10 * time.Second}
}

func (w *ways) getVia(c *http.Client, url string, header ...string) (*http.Response, string, error) {
	req, _ := http.NewRequest("GET", url, nil)
	for i := 0; i < len(header); i += 2 {
		req.Header.Add(header[i], header[i+1])
	}
	resp, err := c.Do(req)
	if err != nil {
		return nil, "", err
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp, string(body), nil
}

func (w *ways) status() map[string]any {
	w.t.Helper()
	_, status := w.controlCall("GET", "/status", nil)
	return status
}

// relayNames is the relay status of each offered name.
func (w *ways) relayNames() map[string]map[string]any {
	out := map[string]map[string]any{}
	rs, _ := w.status()["relay"].(map[string]any)
	names, _ := rs["names"].([]any)
	for _, n := range names {
		m := n.(map[string]any)
		out[m["name"].(string)] = m
	}
	return out
}

func (w *ways) tunnelsUp() int {
	return strings.Count(w.relayLog.String(), "connected with a certificate")
}

// lyingRelay hands the frontend's relayed listener connections from any
// address with any server name, as a relay that lies could.
type lyingRelay struct {
	w     *ways
	conns chan net.Conn
	once  sync.Once
}

func (l *lyingRelay) Accept() (net.Conn, error) {
	c, ok := <-l.conns
	if !ok {
		return nil, net.ErrClosed
	}
	return c, nil
}
func (l *lyingRelay) Close() error   { l.once.Do(func() { close(l.conns) }); return nil }
func (l *lyingRelay) Addr() net.Addr { return &net.TCPAddr{} }

type reportedConn struct {
	net.Conn
	remote net.Addr
}

func (c reportedConn) RemoteAddr() net.Addr { return c.remote }

func (w *ways) lyingRelay() *lyingRelay {
	l := &lyingRelay{w: w, conns: make(chan net.Conn)}
	go w.f.tunnels.serve(l)
	w.t.Cleanup(func() { l.Close() })
	return l
}

// send passes one raw request from client with server name sni.
func (l *lyingRelay) send(client, sni, raw string) *http.Response {
	t := l.w.t
	t.Helper()
	home, visitor := net.Pipe()
	l.conns <- reportedConn{Conn: home, remote: net.TCPAddrFromAddrPort(netip.MustParseAddrPort(client))}
	tc := tls.Client(visitor, &tls.Config{ServerName: sni, RootCAs: l.w.pki.Roots})
	defer tc.Close()
	tc.SetDeadline(time.Now().Add(10 * time.Second))
	if _, err := io.WriteString(tc, raw); err != nil {
		t.Fatal(err)
	}
	resp, err := http.ReadResponse(bufio.NewReader(tc), nil)
	if err != nil {
		t.Fatal(err)
	}
	io.ReadAll(resp.Body)
	return resp
}

func TestRelayOffersOnlyInternetApps(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	w.mustPush(w.doc("open.example.com", "tlsapp.example.com"))
	testkit.Eventually(t, "the relay accepting open and tlsapp", func() bool {
		return w.relay.HasRoute("open.example.com") && w.relay.HasRoute("tlsapp.example.com")
	})
	for _, host := range []string{"gated.example.com", "lanonly.example.com", "home.example.com", "example.com", "a.b.example.com", "x.example.com"} {
		if w.relay.HasRoute(host) {
			t.Errorf("%s was offered with its Internet switch off", host)
		}
	}
	if !w.relayLog.Contains("connected with a certificate for *.example.com") || w.tunnelsUp() != 1 {
		t.Errorf("tunnels: %s", w.relayLog)
	}

	c := w.throughRelay(false, "")
	resp, _, err := w.getVia(c, "https://open.example.com/x")
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("through the relay: %v %v", resp, err)
	}
	app := one(t, w.echo)
	if fmt.Sprint(headerOf(app, "X-Forwarded-For"), headerOf(app, "X-Kelso-Gw-Via")) != "[192.0.0.8] []" {
		t.Errorf("the app got %v", app.Headers)
	}
	if e := w.recentFor("/x"); e["via"] != "relay" || e["origin"] != "internet" || e["client"] != "127.0.0.1" {
		t.Errorf("a relayed visitor from loopback was recorded as %v", e)
	}
	if _, _, err := w.getVia(w.throughRelay(false, ""), "https://lanonly.example.com/"); err == nil {
		t.Error("the relay served an app with Internet off")
	}

	lie := w.lyingRelay()
	for _, host := range []string{"lanonly.example.com", "gated.example.com", "home.example.com", "nope.example.com"} {
		if resp := lie.send("203.0.113.5:4000", host, "GET / HTTP/1.1\r\nHost: "+host+"\r\n\r\n"); resp.StatusCode != 404 {
			t.Errorf("%s through a lying relay: %d", host, resp.StatusCode)
		}
	}
	if n := len(w.echo.take()) + len(w.main.take()); n != 0 {
		t.Errorf("%d requests for names never offered went through", n)
	}

	since := w.status()["relay"].(map[string]any)["since"]
	w.mustPush(w.doc("tlsapp.example.com", "gated.example.com"))
	testkit.Eventually(t, "open withdrawn and gated with its sign-in host offered", func() bool {
		return !w.relay.HasRoute("open.example.com") && w.relay.HasRoute("gated.example.com") && w.relay.HasRoute("home.example.com")
	})
	if rs := w.status()["relay"].(map[string]any); rs["since"] != since || rs["connected"] != true || w.tunnelsUp() != 1 {
		t.Errorf("changing the names redialled: %v then %v", since, rs)
	}
	if resp := lie.send("203.0.113.5:4000", "open.example.com", "GET / HTTP/1.1\r\nHost: open.example.com\r\n\r\n"); resp.StatusCode != 404 {
		t.Errorf("open after its switch went off: %d", resp.StatusCode)
	}

	w.mustPush(w.doc())
	testkit.Eventually(t, "every name withdrawn", func() bool { return !w.relay.HasRoute("tlsapp.example.com") })
	rs := w.status()["relay"].(map[string]any)
	if rs["connected"] != false || !strings.Contains(rs["error"].(string), "no app has its Internet switch on") || len(rs["names"].([]any)) != 0 {
		t.Errorf("with nothing offered: %v", rs)
	}
	doc := w.doc("tlsapp.example.com")
	doc.Relay = nil
	w.mustPush(doc)
	if rs := w.status()["relay"]; rs != nil {
		t.Errorf("without a relay: %v", rs)
	}
}

func TestRelayedVisitorAddresses(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	w.mustPush(w.doc("gated.example.com", "open.example.com"))
	lie := w.lyingRelay()
	for _, client := range []string{"192.168.1.5:4000", "[2001:db8::7]:4000", "[::ffff:10.1.2.3]:4000", "100.64.0.9:4000", "[fd00::9]:4000"} {
		reported := netip.MustParseAddrPort(client).Addr().Unmap()
		want := reported.String()
		if reported.IsPrivate() || want == "100.64.0.9" {
			want = "192.0.0.8"
		}
		raw := "GET /fa/ok-identity/ HTTP/1.1\r\nHost: gated.example.com\r\nX-Forwarded-For: 10.0.0.1\r\nX-Real-Ip: 10.0.0.1\r\nCF-Connecting-IP: 10.0.0.1\r\nTrue-Client-IP: 10.0.0.1\r\nConnection: close\r\n\r\n"
		if resp := lie.send(client, "gated.example.com", raw); resp.StatusCode != 200 {
			t.Fatalf("%s: %d", client, resp.StatusCode)
		}
		recs := w.main.take()
		if len(recs) != 1 || recs[0].Server != "auth" {
			t.Fatalf("%s: /forward-auth got %v", client, recs)
		}
		auth, app := recs[0], one(t, w.echo)
		for _, r := range []rec{auth, app} {
			if fmt.Sprint(headerOf(r, "X-Forwarded-For"), headerOf(r, "X-Real-Ip"), headerOf(r, "CF-Connecting-IP"), headerOf(r, "True-Client-IP")) != fmt.Sprintf("[%s] [%s] [] []", want, want) {
				t.Errorf("%s: %s got %v", client, r.Server, r.Headers)
			}
		}
		if fmt.Sprint(headerOf(auth, "X-Kelso-Gw-Origin"), headerOf(auth, "X-Kelso-Gw-Via")) != "[internet] [relay]" {
			t.Errorf("%s: /forward-auth got %v", client, auth.Headers)
		}
		if e := w.recentFor("/fa/ok-identity/"); e["client"] != reported.String() || e["origin"] != "internet" {
			t.Errorf("%s: recorded as %v", client, e)
		}
	}

	testkit.Eventually(t, "the relay accepting open", func() bool { return w.relay.HasRoute("open.example.com") })
	for _, h2 := range []bool{false, true} {
		resp, body, err := w.getVia(w.throughRelay(h2, "open.example.com"), "https://gated.example.com/")
		if err != nil || resp.StatusCode != 421 || resp.ProtoMajor != map[bool]int{false: 1, true: 2}[h2] {
			t.Errorf("h2=%v: Host other than the server name: %v %q %v", h2, resp, body, err)
		}
	}
	if n := len(w.echo.take()) + len(w.main.take()); n != 0 {
		t.Errorf("%d misdirected requests went through", n)
	}
}

func TestRelayCertificates(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	names := []string{"example.com", "open.example.com", "a.b.example.com"}
	w.mustPush(w.doc(names...))
	testkit.Eventually(t, "each name on its certificate's tunnel", func() bool {
		return w.relay.HasRoute("example.com") && w.relay.HasRoute("open.example.com") && w.relay.HasRoute("a.b.example.com")
	})
	for _, cert := range []string{"example.com", "*.example.com", "*.b.example.com"} {
		if !w.relayLog.Contains("connected with a certificate for " + cert + "\n") {
			t.Errorf("no tunnel presented the certificate for %s: %s", cert, w.relayLog)
		}
	}
	serial := func(host string) string {
		resp, _, err := w.getVia(w.throughRelay(false, ""), "https://"+host+"/")
		if err != nil || resp.StatusCode != 200 {
			t.Fatalf("%s: %v %v", host, resp, err)
		}
		return resp.TLS.PeerCertificates[0].SerialNumber.String()
	}
	for _, host := range names {
		serial(host)
	}
	w.echo.take()
	for _, n := range w.relayNames() {
		if n["certificate"] != "ready" || n["caa"] != "ok" || n["relay"] != "accepted" {
			t.Errorf("status: %v", n)
		}
	}

	before := serial("open.example.com")
	w.issue(time.Now().Add(48*time.Hour), "*.example.com")
	testkit.Eventually(t, "a tunnel with the renewed certificate", func() bool {
		return strings.Count(w.relayLog.String(), "connected with a certificate for *.example.com\n") == 2
	})
	if serial("open.example.com") == before {
		t.Error("visitors still get the old certificate")
	}
	if !w.relay.HasRoute("open.example.com") || w.relayNames()["open.example.com"]["relay"] != "accepted" {
		t.Errorf("after renewal: %v", w.relayNames())
	}
}

// A gateway without a real domain makes its own certificates. A relay that goes
// by the key alone takes it, and one that wants certificates does not.
func TestSelfSigned(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	w := &ways{pki: testkit.New(t), ctx: ctx}
	w.resolver = w.serveCAA(t)
	storage := t.TempDir()
	var f *Frontend
	start := func(f *Frontend) {
		f.tunnels.every = 20 * time.Millisecond
		f.tunnels.log, _ = testkit.Logger(t, "relay client: ")
		if err := f.certs.start(ctx, acmeSettings{domain: "example.com", selfSigned: true, storage: storage}); err != nil {
			t.Fatal(err)
		}
	}
	w.harness = newHarness(t, func(fe *Frontend) { f = fe; start(fe) })
	w.startRelay("127.0.0.1:0", func(c *relay.Config) { c.AllowSuffixes = nil })
	names := []string{"example.com", "open.example.com", "a.b.example.com"}
	w.mustPush(w.doc(names...))
	for _, name := range names {
		testkit.Eventually(t, name+" at the relay", func() bool { return w.relayNames()[name]["relay"] == "accepted" })
		c := w.throughRelay(false, "")
		c.Transport.(*http.Transport).TLSClientConfig.InsecureSkipVerify = true
		resp, _, err := w.getVia(c, "https://"+name+"/")
		if err != nil || resp.StatusCode != 200 {
			t.Fatalf("%s: %v %v", name, resp, err)
		}
		if err := resp.TLS.PeerCertificates[0].VerifyHostname(name); err != nil {
			t.Error(err)
		}
	}
	status := w.status()
	if status["self_signed"] != true || status["acme_account"] != "" || status["caa_record"] != "" {
		t.Errorf("status: %v", status)
	}

	// Kept across a restart, or every browser would warn again.
	before, _ := f.certs.get("*.example.com")
	newHarness(t, func(fe *Frontend) { f = fe; start(fe) })
	testkit.Eventually(t, "the stored certificate", func() bool { _, ok := f.certs.get("*.example.com"); return ok })
	if after, _ := f.certs.get("*.example.com"); after.Leaf.SerialNumber.Cmp(before.Leaf.SerialNumber) != 0 {
		t.Error("a restart made a new certificate")
	}

	w.stopRay()
	w.startRelay("127.0.0.1:0")
	w.mustPush(w.doc(names...))
	testkit.Eventually(t, "the refusal", func() bool {
		rs, _ := w.status()["relay"].(map[string]any)
		return rs["connected"] == false && strings.Contains(fmt.Sprint(rs["error"]), "certificate")
	})
	if w.relay.HasRoute("open.example.com") {
		t.Error("a relay with -allow-suffix took a self-signed gateway")
	}
}

func TestRelayNeedsCAA(t *testing.T) {
	w := newWays(t, map[string][]string{
		"open.example.com":  {goodCAA},
		"other.example.com": {testIssuer + "; validationmethods=dns-01; accounturi=https://ca.example/acme/acct/999"},
	})
	doc := w.doc("open.example.com")
	doc.Hosts = append(doc.Hosts,
		hostDoc{Host: "other.example.com", App: "other", Upstream: w.echo.url.String(), Internet: true},
		hostDoc{Host: "missing.example.com", App: "missing", Upstream: w.echo.url.String(), Internet: true},
		hostDoc{Host: "c.d.example.com", App: "nocert", Upstream: w.echo.url.String(), Internet: true})
	w.mustPush(doc)
	testkit.Eventually(t, "every name checked", func() bool {
		n := w.relayNames()
		return n["open.example.com"]["relay"] == "accepted" && n["other.example.com"]["caa"] != "not checked yet" && n["missing.example.com"]["caa"] != "not checked yet"
	})
	n := w.relayNames()
	fix := `example.com. CAA 0 issue "` + goodCAA + `"`
	if !strings.Contains(n["other.example.com"]["caa"].(string), "to an account other than "+testAccount) ||
		!strings.Contains(n["missing.example.com"]["caa"].(string), `has no CAA record`) ||
		!strings.Contains(n["missing.example.com"]["caa"].(string), `add missing.`+fix) {
		t.Errorf("CAA problems: %v", n)
	}
	for _, name := range []string{"other.example.com", "missing.example.com"} {
		if n[name]["relay"] != "not sent until its CAA check passes" || n[name]["certificate"] != "ready" || w.relay.HasRoute(name) {
			t.Errorf("%s: %v", name, n[name])
		}
	}
	if nc := n["c.d.example.com"]; nc["certificate"] == "ready" || nc["relay"] != "not sent until its certificate is ready" || w.relay.HasRoute("c.d.example.com") {
		t.Errorf("a name without its certificate: %v", nc)
	}
	if rs := w.status()["relay"].(map[string]any); rs["connected"] != false || !strings.Contains(rs["error"].(string), "waiting for the certificate for *.d.example.com") {
		t.Errorf("connected with a certificate missing: %v", rs)
	}
	if got := w.status()["caa_record"]; got != fix {
		t.Errorf("caa_record %q, want %q", got, fix)
	}
	// certmagic registers again when the CA has forgotten the account.
	account, _ := filepath.Glob(filepath.Join(w.f.certs.storage, "acme", "*", "users", "ops@example.com", "ops.json"))
	os.WriteFile(account[0], []byte(`{"location": "https://ca.example/acme/acct/8"}`), 0o600)
	if got := w.status()["caa_record"]; got != strings.Replace(fix, "acct/7", "acct/8", 1) {
		t.Errorf("caa_record with a new account: %q", got)
	}
}

func TestRelayGoneAndBack(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	doc := w.doc("open.example.com", "tlsapp.example.com")
	doc.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{Hosts: []string{"tlsapp.example.com"}}}}
	w.mustPush(doc)
	dropped := func(total float64) {
		t.Helper()
		testkit.Eventually(t, "the routes", func() bool { return w.relay.HasRoute("open.example.com") && w.relay.HasRoute("tlsapp.example.com") })
		if _, _, err := w.getVia(w.throughRelay(false, ""), "https://tlsapp.example.com/"); err == nil {
			t.Error("the relay passed on a visitor its filter drops")
		}
		testkit.Eventually(t, "the drop counted", func() bool { return w.ruleStatus("r-1")["hits"] == total })
	}
	dropped(1)

	var lanFailures, lanRequests atomic.Int64
	ctx, cancel := context.WithCancel(context.Background())
	var wg sync.WaitGroup
	wg.Go(func() {
		c := w.client(false)
		for ctx.Err() == nil {
			lanRequests.Add(1)
			resp, err := c.Get("https://open.example.com/lan")
			if err != nil || resp.StatusCode != 200 {
				lanFailures.Add(1)
			}
			if resp != nil {
				io.Copy(io.Discard, resp.Body)
				resp.Body.Close()
			}
			time.Sleep(5 * time.Millisecond)
		}
	})

	w.stopRay()
	testkit.Eventually(t, "the frontend noticing", func() bool {
		rs := w.status()["relay"].(map[string]any)
		return rs["connected"] == false && rs["error"] != ""
	})
	w.startRelay(w.quic)
	testkit.Eventually(t, "the tunnel back, with no push", func() bool {
		return w.relay.HasRoute("open.example.com") && w.status()["relay"].(map[string]any)["connected"] == true
	})
	dropped(2)
	if resp, _, err := w.getVia(w.throughRelay(false, ""), "https://open.example.com/back"); err != nil || resp.StatusCode != 200 {
		t.Errorf("through the relay again: %v %v", resp, err)
	}
	cancel()
	wg.Wait()
	if lanFailures.Load() != 0 || lanRequests.Load() < 10 {
		t.Errorf("%d of %d LAN requests failed while the relay was away", lanFailures.Load(), lanRequests.Load())
	}
}

// fromConnector sends a raw request on the visitors' listener with server
// name sni, as cloudflared does with an origin server name.
func (h *harness) fromConnector(sni, raw string) *http.Response {
	h.t.Helper()
	resp, _, _, br := h.exchange("visitors", &sni, raw)
	io.ReadAll(io.LimitReader(br, resp.ContentLength))
	return resp
}

func TestWebConnector(t *testing.T) {
	var logs strings.Builder
	var logsMu sync.Mutex
	log.SetOutput(writerFunc(func(p []byte) (int, error) {
		logsMu.Lock()
		defer logsMu.Unlock()
		return logs.Write(p)
	}))
	t.Cleanup(func() { log.SetOutput(os.Stderr) })

	h := newHarness(t)
	doc := h.baseline()
	for i := range doc.Hosts {
		doc.Hosts[i].Internet = doc.Hosts[i].Host != "gated.example.com"
	}
	doc.Connectors = []connectorDoc{{Name: "cloudflare", ServerName: serverName, AddressHeader: "CF-Connecting-IP"}}
	h.mustPush(doc)

	sent := "CF-Ray: 8f00-AMS\r\nCDN-Loop: cloudflare\r\nVia: 1.1 cf\r\nX-Forwarded-For: 10.9.9.9\r\nTrue-Client-IP: 10.9.9.8\r\nCf_Connecting_Ip: 10.9.9.7\r\n"
	for _, c := range []struct{ header, want string }{
		{"CF-Connecting-IP: 203.0.113.7\r\n", "203.0.113.7"},
		{"cf-connecting-ip:  2001:db8::9 \r\n", "2001:db8::9"},
		{"CF-Connecting-IP: ::ffff:198.51.100.4\r\n", "198.51.100.4"},
		{"", "127.0.0.1"},
		{"CF-Connecting-IP: 203.0.113.7\r\nCF-Connecting-IP: 203.0.113.8\r\n", "127.0.0.1"},
		{"CF-Connecting-IP: 203.0.113.7, 203.0.113.8\r\n", "127.0.0.1"},
		{"CF-Connecting-IP: fe80::1%eth0\r\n", "127.0.0.1"},
		{"CF-Connecting-IP: junk\r\n", "127.0.0.1"},
	} {
		for _, host := range []string{"open.example.com", "lanonly.example.com"} {
			path := "/web/" + strconv.Itoa(len(c.header))
			resp := h.fromConnector(serverName, "GET "+path+" HTTP/1.1\r\nHost: "+host+"\r\n"+c.header+sent+"Connection: close\r\n\r\n")
			if resp.StatusCode != 200 {
				t.Fatalf("%s with %q: %d", host, c.header, resp.StatusCode)
			}
			recs := append(h.main.take(), h.echo.take()...)
			if want := map[string]int{"open.example.com": 1, "lanonly.example.com": 2}[host]; len(recs) != want {
				t.Fatalf("%s: %d requests", host, len(recs))
			}
			for _, r := range recs {
				got := fmt.Sprint(headerOf(r, "X-Forwarded-For"), headerOf(r, "X-Real-Ip"))
				want := c.want
				if want == "127.0.0.1" {
					want = "192.0.0.8"
				}
				if got != fmt.Sprintf("[%s] [%s]", want, want) {
					t.Errorf("%s with %q: %s got %s", host, c.header, r.Server, got)
				}
				for _, name := range []string{"CF-Connecting-IP", "Cf_Connecting_Ip", "CF-Ray", "CDN-Loop", "Via", "True-Client-IP"} {
					if headerOf(r, name) != nil {
						t.Errorf("%s got the gateway's %s: %v", r.Server, name, r.Headers)
					}
				}
				if r.Server == "auth" && fmt.Sprint(headerOf(r, "X-Kelso-Gw-Origin"), headerOf(r, "X-Kelso-Gw-Via")) != "[internet] [web]" {
					t.Errorf("/forward-auth got %v", r.Headers)
				}
			}
			if e := h.recentFor(path); e["via"] != "web" || e["origin"] != "internet" || e["client"] != c.want || e["host"] != host {
				t.Errorf("recorded as %v", e)
			}
		}
	}

	for _, c := range []struct {
		sni, host string
		want      int
	}{
		{serverName, "gated.example.com", 404},
		{serverName, "nope.example.com", 404},
		{serverName, serverName, 404},
		{serverName, serverName + ":443", 404},
		{"open.example.com", "open.example.com", 403},
		{"", "open.example.com", 403},
		{"k3xq7mzv2dwp8tq4nb6yhc5rjb.example.com", "open.example.com", 403},
	} {
		resp := h.fromConnector(c.sni, "GET /refused HTTP/1.1\r\nHost: "+c.host+"\r\nCF-Connecting-IP: 203.0.113.7\r\nCF-Ray: 8f00-AMS\r\nConnection: close\r\n\r\n")
		if resp.StatusCode != c.want {
			t.Errorf("server name %q, Host %q: %d, want %d", c.sni, c.host, resp.StatusCode, c.want)
		}
	}
	if n := len(h.echo.take()) + len(h.main.take()); n != 0 {
		t.Errorf("%d refused requests went through", n)
	}

	doc.Connectors = nil
	h.mustPush(doc)
	if resp := h.fromConnector(serverName, "GET / HTTP/1.1\r\nHost: open.example.com\r\nCF-Connecting-IP: 203.0.113.7\r\nConnection: close\r\n\r\n"); resp.StatusCode != 403 {
		t.Errorf("a removed connector: %d", resp.StatusCode)
	}

	_, recent := h.controlCall("GET", "/recent", nil)
	b, _ := json.Marshal(recent)
	label, _, _ := strings.Cut(serverName, ".")
	logsMu.Lock()
	defer logsMu.Unlock()
	if strings.Contains(string(b), label) || strings.Contains(logs.String(), label) {
		t.Errorf("the server name was shown: %s\n%s", b, logs.String())
	}
}

func TestSwitchingOffEndsOpenConnections(t *testing.T) {
	h := newHarness(t)
	doc := h.baseline()
	doc.Hosts[1].Internet = true
	doc.Connectors = []connectorDoc{{Name: "cloudflare", ServerName: serverName, AddressHeader: "CF-Connecting-IP"}}
	h.mustPush(doc)
	// websocket opens one through sni; through the web gateway, from client.
	websocket := func(sni, client string) *bufio.ReadWriter {
		if client != "" {
			client = "CF-Connecting-IP: " + client + "\r\n"
		}
		resp, _, c, br := h.exchange("visitors", &sni, "GET /ws HTTP/1.1\r\nHost: open.example.com\r\n"+client+"Upgrade: websocket\r\nConnection: Upgrade\r\n"+
			"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
		if resp.StatusCode != 101 {
			t.Fatalf("websocket through %s: %d", sni, resp.StatusCode)
		}
		c.SetDeadline(time.Now().Add(3 * time.Second))
		return bufio.NewReadWriter(br, bufio.NewWriter(c))
	}
	alive := func(name string, ws *bufio.ReadWriter) {
		t.Helper()
		ws.WriteString("frame")
		ws.Flush()
		if got, err := ws.Peek(5); string(got) != "frame" {
			t.Errorf("%s: %q %v", name, got, err)
		}
		ws.Discard(5)
	}
	blocked, web, lan := websocket(serverName, "203.0.113.7"), websocket(serverName, "203.0.113.8"), websocket("open.example.com", "")

	doc.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{Addresses: []string{"203.0.113.7", "127.0.0.1"}}}}
	h.mustPush(doc)
	if _, err := blocked.ReadByte(); err != io.EOF {
		t.Errorf("a websocket a new rule blocks: %v", err)
	}
	alive("a websocket from another address after a rule", web)
	alive("a LAN websocket after a rule", lan)

	doc.Lockdowns = map[string]time.Time{"open": time.Now().Add(time.Minute)}
	h.mustPush(doc)
	if _, err := web.ReadByte(); err != io.EOF {
		t.Errorf("a web socket after lockdown: %v", err)
	}
	alive("a LAN websocket during lockdown", lan)
	doc.Lockdowns["open"] = time.Now().Add(-time.Second)
	h.mustPush(doc)
	web = websocket(serverName, "203.0.113.8")

	doc.Hosts[1].Internet = false
	h.mustPush(doc)
	if _, err := web.ReadByte(); err != io.EOF {
		t.Errorf("a websocket through the web gateway after Internet went off: %v", err)
	}
	alive("a LAN websocket after Internet went off", lan)

	// Pausing an app, turning sign-in on, or removing its route ends open LAN sockets too.
	doc.Hosts[1].Paused = true
	h.mustPush(doc)
	if _, err := lan.ReadByte(); err != io.EOF {
		t.Errorf("a LAN websocket after pausing the app: %v", err)
	}

	doc.Hosts[1].Paused = false
	h.mustPush(doc)
	lan = websocket("open.example.com", "")
	doc.Hosts[1].Ask, doc.Hosts[1].Auth = true, true
	h.mustPush(doc)
	if _, err := lan.ReadByte(); err != io.EOF {
		t.Errorf("a LAN websocket after turning sign-in on: %v", err)
	}

	doc.Hosts[1].Ask, doc.Hosts[1].Auth = false, false
	h.mustPush(doc)
	lan = websocket("open.example.com", "")
	doc.Hosts = append(doc.Hosts[:1], doc.Hosts[2:]...)
	h.mustPush(doc)
	if _, err := lan.ReadByte(); err != io.EOF {
		t.Errorf("a LAN websocket after removing the route: %v", err)
	}

	doc = h.baseline()
	h.mustPush(doc)
	lan = websocket("open.example.com", "")
	doc.DirectInternet = !doc.DirectInternet
	h.mustPush(doc)
	alive("a LAN websocket after an unrelated change", lan)
	doc.Hosts[1].App = "another"
	h.mustPush(doc)
	if _, err := lan.ReadByte(); err != io.EOF {
		t.Errorf("a LAN websocket after its host went to another app: %v", err)
	}
}

func TestPausingDuringForwardAuthOpensNothing(t *testing.T) {
	h := newHarness(t)
	doc := h.baseline()
	h.mustPush(doc)
	asked, answer := make(chan struct{}), make(chan struct{})
	slow := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(asked)
		<-answer
	}))
	defer slow.Close()
	h.f.controller, _ = url.Parse(slow.URL)
	go func() {
		defer close(answer)
		<-asked
		doc.Hosts[2].Paused = true
		h.mustPush(doc)
	}()
	sni := "lanonly.example.com"
	resp, _, _, _ := h.exchange("visitors", &sni, "GET /ws HTTP/1.1\r\nHost: lanonly.example.com\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"+
		"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
	if resp.StatusCode == 101 {
		t.Error("a websocket opened to an app paused while the controller was asked")
	}
}

func TestSwitchingOffEndsDirectInternetConnections(t *testing.T) {
	h := newHarness(t, func(f *Frontend) { f.gateways = map[netip.Addr]bool{netip.MustParseAddr("127.0.0.1"): true} })
	doc := h.baseline()
	doc.DirectInternet, doc.Hosts[1].Internet = true, true
	h.mustPush(doc)
	sni := "open.example.com"
	resp, _, c, br := h.exchange("visitors", &sni, "GET /ws HTTP/1.1\r\nHost: open.example.com\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"+
		"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
	if resp.StatusCode != 101 {
		t.Fatalf("websocket: %d", resp.StatusCode)
	}
	h.main.tick = 300 * time.Millisecond
	signIn, err := h.client(false).Get("https://home.example.com/slow")
	if err != nil {
		t.Fatal(err)
	}
	defer signIn.Body.Close()
	doc.Hosts[1].Internet, doc.Hosts[1].Ask = false, true
	h.mustPush(doc)
	if body, err := io.ReadAll(signIn.Body); err != nil || !strings.HasSuffix(string(body), "piece 2\n") {
		t.Errorf("a request to the sign-in host, cut by a push: %q %v", body, err)
	}
	c.SetDeadline(time.Now().Add(3 * time.Second))
	if _, err := br.ReadByte(); err != io.EOF {
		t.Errorf("a direct internet websocket after Internet went off: %v", err)
	}
}

func TestStoppingFinishesRelayedRequests(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	w.echo.tick = 300 * time.Millisecond
	w.mustPush(w.doc("open.example.com"))
	testkit.Eventually(t, "the relay accepting open", func() bool { return w.relay.HasRoute("open.example.com") })
	resp, err := w.throughRelay(false, "").Get("https://open.example.com/slow")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	stopped := w.stopping()
	testkit.Eventually(t, "new visitors refused", func() bool {
		c := w.throughRelay(false, "")
		c.Timeout = time.Second
		_, err := c.Get("https://open.example.com/")
		return err != nil && !os.IsTimeout(err)
	})
	if body, err := io.ReadAll(resp.Body); err != nil || !strings.HasSuffix(string(body), "piece 2\n") {
		t.Errorf("a relayed request cut by stopping: %q %v", body, err)
	}
	<-stopped
}

func TestStoppingWithAnIdleTunnelIsQuick(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	w.mustPush(w.doc("open.example.com"))
	testkit.Eventually(t, "the relay accepting open", func() bool { return w.relay.HasRoute("open.example.com") })
	select {
	case <-w.stopping():
	case <-time.After(2 * time.Second):
		t.Fatal("stopping waits for a tunnel that carries no request")
	}
	testkit.Eventually(t, "the relay dropping open", func() bool { return !w.relay.HasRoute("open.example.com") })
}

func (w *ways) stopping() <-chan struct{} {
	stopped := make(chan struct{})
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		w.stop(ctx)
		close(stopped)
	}()
	return stopped
}

type writerFunc func([]byte) (int, error)

func (f writerFunc) Write(p []byte) (int, error) { return f(p) }

// TestSwapsUnderLoadOnEveryWayIn swaps upstreams and Internet switches while
// visitors come directly, through the relay and through a web gateway.
func TestSwapsUnderLoadOnEveryWayIn(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	other := startRaw(t, "other", nil)
	connectors := []connectorDoc{{Name: "cloudflare", ServerName: serverName, AddressHeader: "CF-Connecting-IP"}}
	docs := []configDoc{w.doc("open.example.com"), w.doc("open.example.com", "tlsapp.example.com")}
	for i := range docs {
		rev := int64(i)
		docs[i].Revision, docs[i].Connectors = &rev, connectors
	}
	docs[1].Hosts[1].Upstream = other.url.String()
	w.mustPush(docs[0])
	testkit.Eventually(t, "the relay accepting open", func() bool { return w.relay.HasRoute("open.example.com") })

	web := w.client(false)
	web.Transport.(*http.Transport).TLSClientConfig.ServerName = serverName
	clients := map[string]*http.Client{"direct": w.client(false), "relay": w.throughRelay(false, ""), "relay h2": w.throughRelay(true, ""), "web": web}
	var failures sync.Map
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	var wg sync.WaitGroup
	for name, c := range clients {
		wg.Go(func() {
			var header []string
			if name == "web" {
				header = []string{"CF-Connecting-IP", "203.0.113.7"}
			}
			for ctx.Err() == nil {
				resp, _, err := w.getVia(c, "https://open.example.com/load", header...)
				if err != nil || resp.StatusCode != 200 {
					failures.Store(name, fmt.Sprint(resp, err))
				}
			}
		})
	}
	pushes := 0
	for ctx.Err() == nil {
		w.mustPush(docs[pushes%2])
		pushes++
		time.Sleep(time.Millisecond)
	}
	wg.Wait()
	failures.Range(func(k, v any) bool {
		t.Errorf("%s failed during %d swaps: %v", k, pushes, v)
		return true
	})
	if len(w.echo.take()) == 0 || len(other.take()) == 0 || w.tunnelsUp() != 1 {
		t.Errorf("requests did not reach both revisions' upstreams, or the tunnel redialled: %s", w.relayLog)
	}
}

func TestRelayDomain(t *testing.T) {
	const domain = "home.example.com"
	doc, err := checkRelay(relayDoc{Address: domain, Key: relayKey}, domain)
	if err != nil {
		t.Fatal(err)
	}
	server := testkit.ServeDNS(t, dns.HandlerFunc(func(w dns.ResponseWriter, req *dns.Msg) {
		q := req.Question[0]
		m := new(dns.Msg).SetReply(req)
		if q.Name != "_bouncer-check.home.example.com." {
			t.Errorf("lookup for %s", q.Name)
		}
		record := "A 192.0.2.1"
		if q.Qtype == dns.TypeAAAA {
			record = "AAAA 2001:db8::1"
		}
		rr, err := dns.NewRR(q.Name + " 60 IN " + record)
		if err != nil {
			t.Error(err)
		}
		m.Answer = []dns.RR{rr}
		_ = w.WriteMsg(m)
	}), false)
	ts := &tunnels{domain: domain, resolver: &caa.Resolver{Servers: []string{server}}}
	cfg := ts.relayConfig(doc)
	host, port, err := net.SplitHostPort(cfg.Relay)
	if err != nil || port != "43010" || cfg.LookupIP == nil {
		t.Fatalf("cannot discover relay at %q", cfg.Relay)
	}
	ips, err := cfg.LookupIP(t.Context(), host)
	if err != nil || fmt.Sprint(ips) != "[192.0.2.1 2001:db8::1]" {
		t.Fatalf("relay addresses %v: %v", ips, err)
	}
}

func TestStatusSaysTheRelayIsFlooded(t *testing.T) {
	w := newWays(t, map[string][]string{"example.com": {goodCAA}})
	w.stopRay()
	w.startRelay(w.quic, func(c *relay.Config) { c.MaxConns = 1 })
	doc := w.baseline()
	doc.Hosts[1].Internet = true
	doc.Relay = &relayDoc{Address: w.quic, Key: relayKey}
	w.mustPush(doc)
	relayed := func() map[string]any { s, _ := w.status()["relay"].(map[string]any); return s }
	testkit.Eventually(t, "the tunnel", func() bool { return relayed()["connected"] == true })
	if got := relayed()["closed_until"]; got != nil {
		t.Errorf("closed until %v before the flood", got)
	}
	// One that says nothing keeps the only place for 5 seconds.
	testkit.Eventually(t, "the status to say so", func() bool {
		if c, err := net.Dial("tcp", w.relay.TLSAddr()); err == nil {
			t.Cleanup(func() { c.Close() })
		}
		until, _ := relayed()["closed_until"].(string)
		at, err := time.Parse(time.RFC3339Nano, until)
		return err == nil && time.Until(at) > 4*time.Minute
	})
}
