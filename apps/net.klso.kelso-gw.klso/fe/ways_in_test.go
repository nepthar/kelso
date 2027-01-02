package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"maps"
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
	"github.com/nepthar/kelso/apps/kelso-gw/fe/testkit"
	"github.com/nepthar/kelso/bouncer/relay"
)

const (
	sourcePeer  = "10.0.0.5"
	serverName  = "k0123456789abcdef0123456789abcdef.example.com"
	testIssuer  = "test-ca.example"
	testAccount = "https://ca.example/acme/acct/7"
	relayKey    = "test-relay-key-0123456789abcdef0123"
	goodCAA     = testIssuer + "; validationmethods=dns-01; accounturi=" + testAccount
)

// ways is a frontend whose certificates come from a test CA, with a real
// relay on loopback.
type ways struct {
	*harness
	pki      *testkit.PKI
	ctx      context.Context
	quic     string
	relay    *relay.Relay
	relayLog *testkit.Lines
	stopRay  func()
}

func newWays(t *testing.T, change ...func(*Frontend)) *ways {
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	w := &ways{pki: testkit.New(t), ctx: ctx}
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
		f.tunnels.every = 20 * time.Millisecond
		f.tunnels.log, _ = testkit.Logger(t, "relay client: ")
		f.certs.start(ctx, acmeSettings{email: "ops@example.com", ca: ca.URL + "/directory", storage: storage})
	}}, change...)...)
	for _, name := range []string{"*.example.com", "*.b.example.com"} {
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

func (w *ways) startRelay(quic string) {
	w.t.Helper()
	logger, lines := testkit.Logger(w.t, "relay: ")
	cfg := relay.Config{TLSAddr: "127.0.0.1:0", HTTPAddr: "127.0.0.1:0", QUICAddr: quic, Key: relayKey, Slots: 256, Refusals: 64, Logger: logger}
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
	doc := w.baseline(hostDoc{Host: "apex.example.com", App: "apex", Upstream: w.echo.url.String()},
		hostDoc{Host: "a.b.example.com", App: "nested", Upstream: w.echo.url.String()})
	doc.Relay = &relayConfig{relayDoc: relayDoc{Address: w.quic, Key: relayKey}}
	for i := range doc.Hosts {
		doc.Hosts[i].Internet = slices.Contains(hosts, doc.Hosts[i].Host)
	}
	return carried(doc)
}

// carried lets the relay carry every name doc offers, as a controller whose
// CAA checks all passed would.
func carried(doc configDoc) configDoc {
	names := map[string]bool{}
	for _, h := range doc.Hosts {
		if h.Internet {
			names[h.Host] = true
			names[doc.AuthHost] = true
		}
	}
	doc.Relay.Names = slices.Sorted(maps.Keys(names))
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
	return strings.Count(w.relayLog.String(), "home connected")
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
	// Close the unbuffered pipe first so tls.Conn.Close does not wait 5s to send close_notify.
	defer func() { visitor.Close(); tc.Close() }()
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
	w := newWays(t)
	w.mustPush(w.doc("open.example.com", "tlsapp.example.com"))
	testkit.Eventually(t, "the relay accepting open and tlsapp", func() bool {
		return w.relay.HasRoute("open.example.com") && w.relay.HasRoute("tlsapp.example.com")
	})
	for _, host := range []string{"gated.example.com", "lanonly.example.com", "apex.example.com", "a.b.example.com", "x.example.com"} {
		if w.relay.HasRoute(host) {
			t.Errorf("%s was offered with its Internet switch off", host)
		}
	}
	if w.tunnelsUp() != 1 {
		t.Errorf("tunnels: %s", w.relayLog)
	}

	c := w.throughRelay(false, "")
	resp, _, err := w.getVia(c, "https://open.example.com/x")
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("through the relay: %v %v", resp, err)
	}
	if auth := one(t, w.main); auth.Server != "auth" {
		t.Fatalf("expected authorization, got %v", auth)
	}
	app := one(t, w.echo)
	if fmt.Sprint(headerOf(app, "X-Forwarded-For"), headerOf(app, "Kelso-Gw-Via")) != "[192.0.0.8] []" {
		t.Errorf("the app got %v", app.Headers)
	}
	if e := w.recentFor("/x"); e["via"] != "relay" || e["origin"] != "internet" || e["client"] != "127.0.0.1" {
		t.Errorf("a relayed visitor from loopback was recorded as %v", e)
	}
	if _, _, err := w.getVia(w.throughRelay(false, ""), "https://lanonly.example.com/"); err == nil {
		t.Error("the relay served an app with Internet off")
	}

	lie := w.lyingRelay()
	for _, host := range []string{"lanonly.example.com", "gated.example.com", "nope.example.com"} {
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
	testkit.Eventually(t, "refusal in Live after the name change report", func() bool {
		e := w.recentFor("")
		return e["refusal"] == "unknown-name" && e["host"] == "lanonly.example.com" && e["client"] == "127.0.0.1" && e["via"] == "relay"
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
	if rs["connected"] != true || len(rs["names"].([]any)) != 0 {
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
	t.Parallel()
	w := newWays(t)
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
		if fmt.Sprint(headerOf(auth, "Kelso-Gw-Origin"), headerOf(auth, "Kelso-Gw-Via")) != "[internet] [relay]" {
			t.Errorf("%s: /forward-auth got %v", client, auth.Headers)
		}
		if e := w.recentFor("/fa/ok-identity/"); e["client"] != reported.String() || e["origin"] != "internet" {
			t.Errorf("%s: recorded as %v", client, e)
		}
	}

	testkit.Eventually(t, "the relay accepting open", func() bool { return w.relay.HasRoute("open.example.com") })
	for _, h2 := range []bool{false, true} {
		resp, body, err := w.getVia(w.throughRelay(h2, "open.example.com"), "https://gated.example.com/")
		if err != nil || resp.StatusCode != 421 || resp.ProtoMajor != 1 || resp.TLS.NegotiatedProtocol == "h2" {
			t.Errorf("h2=%v: Host other than the server name: %v %q %v", h2, resp, body, err)
		}
	}
	if n := len(w.echo.take()) + len(w.main.take()); n != 0 {
		t.Errorf("%d misdirected requests went through", n)
	}
}

func TestRelayCertificates(t *testing.T) {
	w := newWays(t)
	names := []string{"apex.example.com", "open.example.com", "a.b.example.com"}
	w.mustPush(w.doc(names...))
	testkit.Eventually(t, "one tunnel for all certificates", func() bool {
		return w.relay.HasRoute("apex.example.com") && w.relay.HasRoute("open.example.com") && w.relay.HasRoute("a.b.example.com")
	})
	if w.tunnelsUp() != 1 {
		t.Fatal(w.relayLog)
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
		if n["certificate"] != "ready" || n["relay"] != "accepted" {
			t.Errorf("status: %v", n)
		}
	}

	before := serial("open.example.com")
	w.issue(time.Now().Add(48*time.Hour), "*.example.com")
	if w.tunnelsUp() != 1 {
		t.Fatal("renewal replaced tunnel")
	}
	if serial("open.example.com") == before {
		t.Error("visitors still get the old certificate")
	}
	if !w.relay.HasRoute("open.example.com") || w.relayNames()["open.example.com"]["relay"] != "accepted" {
		t.Errorf("after renewal: %v", w.relayNames())
	}
}

func TestSelfSigned(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	w := &ways{pki: testkit.New(t), ctx: ctx}
	storage := t.TempDir()
	var f *Frontend
	start := func(f *Frontend) {
		f.tunnels.every = 20 * time.Millisecond
		f.tunnels.log, _ = testkit.Logger(t, "relay client: ")
		if err := f.certs.start(ctx, acmeSettings{selfSigned: true, storage: storage}); err != nil {
			t.Fatal(err)
		}
	}
	w.harness = newHarness(t, func(fe *Frontend) { f = fe; start(fe) })
	w.startRelay("127.0.0.1:0")
	names := []string{"apex.example.com", "open.example.com", "a.b.example.com"}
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
	if status["self_signed"] != true || status["acme_account"] != "" || status["acme_directory"] != "" {
		t.Errorf("status: %v", status)
	}

	// Kept across a restart, or every browser would warn again.
	before, _ := f.certs.get("*.example.com")
	newHarness(t, func(fe *Frontend) { f = fe; start(fe) }).mustPush(w.doc(names...))
	testkit.Eventually(t, "the stored certificate", func() bool { _, ok := f.certs.get("*.example.com"); return ok })
	if after, _ := f.certs.get("*.example.com"); after.Leaf.SerialNumber.Cmp(before.Leaf.SerialNumber) != 0 {
		t.Error("a restart made a new certificate")
	}

}

// The controller checks CAA records and names what the relay may carry. The
// frontend sends those names alone, each once its certificate is ready.
func TestRelayCarriesOnlyNamedNames(t *testing.T) {
	w := newWays(t)
	doc := w.doc("open.example.com")
	doc.Hosts = append(doc.Hosts,
		hostDoc{Host: "held.example.com", App: "held", Upstream: w.echo.url.String(), Internet: true},
		hostDoc{Host: "c.d.example.com", App: "nocert", Upstream: w.echo.url.String(), Internet: true})
	doc.Relay.Names = []string{"open.example.com", "c.d.example.com"}
	w.mustPush(doc)
	testkit.Eventually(t, "the named name at the relay", func() bool { return w.relayNames()["open.example.com"]["relay"] == "accepted" })
	n := w.relayNames()
	if _, listed := n["held.example.com"]; listed || w.relay.HasRoute("held.example.com") {
		t.Errorf("a name the controller held back: %v", n)
	}
	if nc := n["c.d.example.com"]; nc["certificate"] == "ready" || nc["relay"] != "not sent until its certificate is ready" || w.relay.HasRoute("c.d.example.com") {
		t.Errorf("a name without its certificate: %v", nc)
	}
	if rs := w.status()["relay"].(map[string]any); rs["connected"] != true || rs["error"] != "" {
		t.Errorf("connected with a certificate missing: %v", rs)
	}
	// Still served to the internet another way, as through a web gateway.
	if !w.f.routing.Load().offered["held.example.com"] {
		t.Error("a held name is no longer offered")
	}
	// A relay that sends a held name anyway is not believed.
	rt := w.f.routing.Load()
	if rt.admits(&visit{via: "relay", host: "held.example.com"}) || !rt.admits(&visit{via: "relay", host: "open.example.com"}) {
		t.Error("relayed visitors are not admitted by the names the relay may carry")
	}
	doc.Relay.Names = nil
	w.mustPush(doc)
	if !admit(w.f.routing.Load()).Close {
		t.Error("the relay gate is open with no name for the relay to carry")
	}
	doc.Relay.Names = []string{"elsewhere.example.com"}
	if code, body := w.push(doc); code != 400 || !strings.Contains(fmt.Sprint(body), "not a name offered to the internet") {
		t.Errorf("a relay name that is not offered: %d %v", code, body)
	}

	// All the controller needs to check CAA records with.
	status := w.status()
	if status["acme_account"] != testAccount || !strings.HasSuffix(status["acme_directory"].(string), "/directory") {
		t.Errorf("status: %v %v", status["acme_account"], status["acme_directory"])
	}
	// certmagic registers again when the CA has forgotten the account.
	account, _ := filepath.Glob(filepath.Join(w.f.certs.storage, "acme", "*", "users", "ops@example.com", "ops.json"))
	os.WriteFile(account[0], []byte(`{"location": "https://ca.example/acme/acct/8"}`), 0o600)
	if got := w.status()["acme_account"]; got != strings.Replace(testAccount, "acct/7", "acct/8", 1) {
		t.Errorf("acme_account with a new account: %q", got)
	}
}

func TestRelayGoneAndBack(t *testing.T) {
	t.Parallel()
	w := newWays(t)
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
	resp, _, _, br := h.exchange("source", &sni, raw)
	io.ReadAll(io.LimitReader(br, resp.ContentLength))
	return resp
}

func (h *harness) dropped(raw, path, reason string) {
	h.t.Helper()
	sni := serverName
	h.exchange("drop", &sni, raw)
	e := h.recentFor(path)
	if e["client"] != "" || e["peer"] != sourcePeer || e["refusal"] != reason || e["blockable"] != false {
		h.t.Fatalf("dropped request: %v", e)
	}
}

func TestSourceTrust(t *testing.T) {
	h := newHarness(t)
	doc := h.baseline()
	doc.Hosts[1].Internet = true
	doc.Connectors = []connectorDoc{{Name: "edge", Peer: sourcePeer, ServerName: serverName, AddressHeader: "x-forwarded-for"}}
	h.mustPush(doc)
	const start = "GET /source HTTP/1.1\r\nHost: open.example.com\r\n"
	const end = "Connection: close\r\n\r\n"
	const chain = "X-Forwarded-For: 10.0.0.1, 203.0.113.1\r\nx-forwarded-for: bogus, "
	for _, bad := range []string{"", "junk", "1.2.3.4:99", "[::1]", "203.0.113.1, ", "::", "::ffff:0.0.0.0", "224.0.0.1", "255.255.255.255"} {
		h.dropped(start+chain+bad+"\r\n"+end, "/source", "invalid-visitor")
	}
	if r := h.fromConnector(serverName, start+chain+"2001:db8::1\r\n"+end); r.StatusCode != 200 || h.recentFor("/source")["client"] != "2001:db8::1" {
		t.Fatal("did not select last address")
	}
	h.main.take()
	h.echo.take()
	c := &doc.Connectors[0]
	c.AddressHeader = "X-Visitor-IP"
	c.Peer = "192.0.2.3"
	h.mustPush(doc)
	const custom = "X-Visitor-IP: 203.0.113.9\r\nX_Visitor_IP: 10.0.0.1\r\n"
	if r := h.fromConnector(serverName, start+custom+end); r.StatusCode != 403 || h.recentFor("/source")["refusal"] != "wrong-peer" {
		t.Fatal("wrong peer")
	}
	if r, _ := h.get("https://lanonly.example.com/", "X_Visitor_IP", "10.0.0.1"); r.StatusCode != 403 {
		t.Fatal("custom header from LAN accepted")
	}
	if e := h.recentFor("/"); e["client"] != "" || e["peer"] != "127.0.0.1" || e["blockable"] != false {
		t.Errorf("untrusted peer: %v", e)
	}
	c.Peer = sourcePeer
	h.mustPush(doc)
	if r := h.fromConnector(serverName, start+custom+end); r.StatusCode != 200 {
		t.Fatal(r.Status)
	}
	for _, r := range []rec{one(t, h.main), one(t, h.echo)} {
		if headerOf(r, "X-Visitor-IP") != nil || headerOf(r, "X_Visitor_IP") != nil || headerValue(r.Headers, "X-Forwarded-For") != "203.0.113.9" {
			t.Error(r.Headers)
		}
	}
	doc.Connectors = nil
	h.mustPush(doc)
	if r := h.fromConnector(serverName, start+end); r.StatusCode != 403 {
		t.Fatal("deleted source became LAN")
	}
}

func TestSourceHTTP2(t *testing.T) {
	h := newHarness(t)
	doc := h.baseline()
	doc.Hosts[1].Internet = true
	doc.Connectors = []connectorDoc{{Name: "edge", Peer: "127.0.0.1", ServerName: serverName, AddressHeader: "X-Forwarded-For"}}
	h.mustPush(doc)
	c := h.client(true)
	defer c.CloseIdleConnections()
	c.Transport.(*http.Transport).TLSClientConfig.ServerName = serverName
	const target = "https://open.example.com/"
	if _, err := c.Get(target); err == nil || h.recentFor("/")["refusal"] != "missing-visitor" {
		t.Fatalf("missing visitor: %v", err)
	}
	req, _ := http.NewRequest("GET", target, nil)
	req.Header.Add("X-Forwarded-For", "192.0.2.7")
	req.Header.Add("X-Forwarded-For", "203.0.113.8")
	resp, err := c.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.ProtoMajor != 2 || resp.StatusCode != 200 || h.recentFor("/")["client"] != "203.0.113.8" {
		t.Fatal(resp)
	}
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
	doc.Connectors = []connectorDoc{{Name: "cloudflare", ServerName: serverName, Peer: sourcePeer, AddressHeader: "CF-Connecting-IP"}}
	h.mustPush(doc)

	sent := "CF-Ray: 8f00-AMS\r\nCDN-Loop: cloudflare\r\nVia: 1.1 cf\r\nX-Forwarded-For: 10.9.9.9\r\nTrue-Client-IP: 10.9.9.8\r\nCf_Connecting_Ip: 10.9.9.7\r\n"
	for _, c := range []struct{ header, want string }{
		{"CF-Connecting-IP: 203.0.113.7\r\n", "203.0.113.7"},
		{"cf-connecting-ip:  2001:db8::9 \r\n", "2001:db8::9"},
		{"CF-Connecting-IP: ::ffff:198.51.100.4\r\n", "198.51.100.4"},
		{"CF-Connecting-IP: 127.0.0.1\r\n", "127.0.0.1"},
		{"", "missing-visitor"},
		{"CF-Connecting-IP: 203.0.113.7\r\nCF-Connecting-IP: 203.0.113.8\r\n", "invalid-visitor"},
		{"CF-Connecting-IP: 203.0.113.7, 203.0.113.8\r\n", "invalid-visitor"},
		{"CF-Connecting-IP: fe80::1%eth0\r\n", "invalid-visitor"},
		{"CF-Connecting-IP: junk\r\n", "invalid-visitor"},
	} {
		for _, host := range []string{"open.example.com", "lanonly.example.com"} {
			path := "/web/" + strconv.Itoa(len(c.header))
			raw := "GET " + path + " HTTP/1.1\r\nHost: " + host + "\r\n" + c.header + sent + "Connection: close\r\n\r\n"
			if strings.HasSuffix(c.want, "-visitor") {
				h.dropped(raw, path, c.want)
				continue
			}
			resp := h.fromConnector(serverName, raw)
			if resp.StatusCode != 200 {
				t.Fatalf("%s with %q: %d", host, c.header, resp.StatusCode)
			}
			recs := append(h.main.take(), h.echo.take()...)
			if len(recs) != 2 || recs[0].Server != "auth" {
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
				if r.Server == "auth" && fmt.Sprint(headerOf(r, "Kelso-Gw-Origin"), headerOf(r, "Kelso-Gw-Via")) != "[internet] [web]" {
					t.Errorf("/forward-auth got %v", r.Headers)
				}
			}
			if e := h.recentFor(path); e["source"] != "cloudflare" || e["peer"] != sourcePeer || e["via"] != "web" || e["origin"] != "internet" || e["client"] != c.want || e["host"] != host {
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
	for _, host := range []string{"gated.example.com", "nope.example.com"} {
		for _, c := range []struct{ accept, want string }{{"", ""}, {"text/html", "404 page not found\n"}} {
			sni := serverName
			resp, _, _, _ := h.exchange("source", &sni, "GET /refused HTTP/1.1\r\nHost: "+host+"\r\nAccept: "+c.accept+"\r\nCF-Connecting-IP: 203.0.113.7\r\nConnection: close\r\n\r\n")
			body, _ := io.ReadAll(resp.Body)
			if resp.StatusCode != 404 || string(body) != c.want {
				t.Errorf("web %s accepting %q: %d %q", host, c.accept, resp.StatusCode, body)
			}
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
	t.Parallel()
	h := newHarness(t)
	doc := h.baseline()
	doc.Hosts[1].Internet = true
	doc.Connectors = []connectorDoc{{Name: "cloudflare", ServerName: serverName, Peer: sourcePeer, AddressHeader: "CF-Connecting-IP"}}
	h.mustPush(doc)
	// websocket opens one through sni; through the web gateway, from client.
	websocket := func(sni, client string) *bufio.ReadWriter {
		listener := "visitors"
		if client != "" {
			listener = "source"
			client = "CF-Connecting-IP: " + client + "\r\n"
		}
		resp, _, c, br := h.exchange(listener, &sni, "GET /ws HTTP/1.1\r\nHost: open.example.com\r\n"+client+"Upgrade: websocket\r\nConnection: Upgrade\r\n"+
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

	// A controller revocation also ends a socket when the route stays up.
	doc.Hosts[1].Revision = "new-grants"
	h.mustPush(doc)
	if _, err := lan.ReadByte(); err != io.EOF {
		t.Errorf("a LAN websocket after a grant was revoked: %v", err)
	}
	lan = websocket("open.example.com", "")

	// Pausing an app, turning Local off, or removing its route ends open LAN sockets too.
	doc.Hosts[1].Paused = true
	h.mustPush(doc)
	if _, err := lan.ReadByte(); err != io.EOF {
		t.Errorf("a LAN websocket after pausing the app: %v", err)
	}

	doc.Hosts[1].Paused, doc.Hosts[1].Internet = false, true
	h.mustPush(doc)
	lan, web = websocket("open.example.com", ""), websocket(serverName, "203.0.113.8")
	doc.LocalOff = true
	h.mustPush(doc)
	if _, err := lan.ReadByte(); err != io.EOF {
		t.Errorf("a LAN websocket after turning Local off: %v", err)
	}
	if resp, body := h.get("https://open.example.com/"); resp.StatusCode != 403 || body != "Forbidden\n" {
		t.Errorf("a LAN request with Local off: %d %q", resp.StatusCode, body)
	}
	// Internet traffic and the admin listener stay unaffected when Local is off.
	alive("a web socket after turning Local off", web)
	doc.Connectors = nil
	h.mustPush(doc)
	if _, err := web.ReadByte(); err != io.EOF {
		t.Errorf("source websocket after removal: %v", err)
	}
	doc.LocalOff = false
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
	doc.InternetOff = !doc.InternetOff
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
	t.Parallel()
	h := newHarness(t, func(f *Frontend) { f.gateways = map[netip.Addr]bool{netip.MustParseAddr("127.0.0.1"): true} })
	doc := h.baseline()
	doc.Hosts[0].Internet, doc.Hosts[1].Internet = true, true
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
	doc.Hosts[1].Internet = false
	h.mustPush(doc)
	if body, err := io.ReadAll(signIn.Body); err != nil || !strings.HasSuffix(string(body), "piece 2\n") {
		t.Errorf("a request to the sign-in host while another route is offered, cut by a push: %q %v", body, err)
	}
	c.SetDeadline(time.Now().Add(3 * time.Second))
	if _, err := br.ReadByte(); err != io.EOF {
		t.Errorf("a direct internet websocket after its route left the internet: %v", err)
	}
	// Turning Internet off cuts direct connections to every offered host too.
	doc.Hosts[1].Internet = true
	h.mustPush(doc)
	resp, _, c2, br2 := h.exchange("visitors", &sni, "GET /ws HTTP/1.1\r\nHost: open.example.com\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"+
		"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
	if resp.StatusCode != 101 {
		t.Fatalf("reopened websocket: %d", resp.StatusCode)
	}
	doc.InternetOff = true
	h.mustPush(doc)
	c2.SetDeadline(time.Now().Add(3 * time.Second))
	if _, err := br2.ReadByte(); err != io.EOF {
		t.Errorf("a direct internet websocket after internet_off: %v", err)
	}
}

func TestStoppingFinishesRelayedRequests(t *testing.T) {
	w := newWays(t)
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
	w := newWays(t)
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
	t.Parallel()
	w := newWays(t)
	other := startRaw(t, "other", nil)
	connectors := []connectorDoc{{Name: "cloudflare", ServerName: serverName, Peer: sourcePeer, AddressHeader: "CF-Connecting-IP"}}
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
	web.Transport.(*http.Transport).DialContext = func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "tcp", w.proxy)
	}
	clients := map[string]*http.Client{"direct": w.client(false), "relay": w.throughRelay(false, ""), "relay offering h2": w.throughRelay(true, ""), "web": web}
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
