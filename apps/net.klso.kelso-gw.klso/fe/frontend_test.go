package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/netip"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/caddyserver/certmagic"
	"github.com/libdns/libdns"
)

const testKey = "test-link-key"

// rec is what a raw server received, as testdata/traefik_baseline.json records it.
type rec struct {
	Server      string   `json:"server"`
	RequestLine string   `json:"request_line"`
	Headers     []string `json:"headers"`
	Body        string   `json:"body"`
	Trailers    []string `json:"trailers"`
}

// rawServer plays echo, main or admin as testdata/README.md describes them,
// recording each request's headers exactly as they arrived.
type rawServer struct {
	name string
	url  *url.URL
	tick time.Duration
	mu   sync.Mutex
	recs []rec
}

func startRaw(t *testing.T, name string, tlsConf *tls.Config) *rawServer {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	scheme := "http"
	if tlsConf != nil {
		ln, scheme = tls.NewListener(ln, tlsConf), "https"
	}
	s := &rawServer{name: name, url: &url.URL{Scheme: scheme, Host: ln.Addr().String()}, tick: 20 * time.Millisecond}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go s.handle(c)
		}
	}()
	return s
}

func (s *rawServer) take() []rec {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := s.recs
	s.recs = nil
	return out
}

func readLine(br *bufio.Reader) (string, error) {
	l, err := br.ReadString('\n')
	return strings.TrimRight(l, "\r\n"), err
}

func (s *rawServer) handle(c net.Conn) {
	defer c.Close()
	br := bufio.NewReader(c)
	line, err := readLine(br)
	if err != nil {
		return
	}
	r := rec{Server: s.name, RequestLine: line}
	low := map[string]string{}
	for {
		l, err := readLine(br)
		if err != nil {
			return
		}
		if l == "" {
			break
		}
		r.Headers = append(r.Headers, l)
		n, v, _ := strings.Cut(l, ":")
		low[strings.ToLower(n)] = strings.TrimSpace(v)
	}
	if strings.Contains(strings.ToLower(low["transfer-encoding"]), "chunked") {
		body, _ := io.ReadAll(httputil.NewChunkedReader(br))
		r.Body = string(body)
		for {
			l, err := readLine(br)
			if err != nil || l == "" {
				break
			}
			r.Trailers = append(r.Trailers, l)
		}
	} else if n, err := strconv.Atoi(low["content-length"]); err == nil {
		body := make([]byte, n)
		io.ReadFull(br, body)
		r.Body = string(body)
	}
	path := strings.Fields(line)[1]
	if s.name == "main" && strings.HasPrefix(path, "/forward-auth") {
		r.Server = "auth"
		s.record(r)
		forwardAuth(c, low["x-forwarded-uri"])
		return
	}
	s.record(r)
	send := func(status string, headers []string, body string) {
		fmt.Fprintf(c, "HTTP/1.1 %s\r\n%s\r\n%s", status, strings.Join(append(headers, ""), "\r\n"), body)
	}
	answer := regexp.MustCompile(`/answer/(\d+)/(\d*)`).FindStringSubmatch(path)
	switch {
	case answer != nil:
		headers := []string{"Content-Length: 0", "Connection: close"}
		if answer[2] != "" {
			headers = append(headers, "Kelso-Gw-Count: "+answer[2])
		}
		send(answer[1]+" Answer", headers, "")
	case strings.EqualFold(low["upgrade"], "websocket"):
		send("101 Switching Protocols", []string{"Upgrade: websocket", "Connection: Upgrade", "Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo="}, "")
		io.Copy(c, br)
	case strings.Contains(path, "/sse") || strings.Contains(path, "/slow"):
		sse := strings.Contains(path, "/sse")
		send("200 OK", []string{"Content-Type: " + map[bool]string{true: "text/event-stream", false: "application/octet-stream"}[sse], "Transfer-Encoding: chunked"}, "")
		for i := range 3 {
			piece := fmt.Sprintf("piece %d\n", i)
			if sse {
				piece = fmt.Sprintf("data: event %d\n\n", i)
			}
			fmt.Fprintf(c, "%x\r\n%s\r\n", len(piece), piece)
			time.Sleep(s.tick)
		}
		io.WriteString(c, "0\r\n\r\n")
	case strings.Contains(path, "/hang"):
		io.Copy(io.Discard, br)
	case strings.Contains(path, "/trailers"):
		send("200 OK", []string{"Content-Type: application/grpc", "Transfer-Encoding: chunked", "Trailer: Grpc-Status, Grpc-Message"}, "")
		io.WriteString(c, "5\r\nhello\r\n0\r\nGrpc-Status: 0\r\nGrpc-Message: ok\r\n\r\n")
	default:
		body, _ := json.Marshal(r)
		send("200 OK", []string{"Content-Type: application/json", "Content-Length: " + strconv.Itoa(len(body)), "Connection: close"}, string(body))
	}
}

// forwardAuth answers as the /fa/<mode>/ in the visitor's path says.
func forwardAuth(c net.Conn, uri string) {
	mode := "ok-nocookie"
	if _, rest, ok := strings.Cut(uri, "/fa/"); ok {
		mode, _, _ = strings.Cut(rest, "/")
	}
	send := func(status string, headers []string, body string) {
		headers = append(headers, "Content-Length: "+strconv.Itoa(len(body)))
		fmt.Fprintf(c, "HTTP/1.1 %s\r\n%s\r\n\r\n%s", status, strings.Join(headers, "\r\n"), body)
	}
	extra := []string{"X-Not-Listed: from-auth", "Set-Cookie: fa_ok=1; Path=/"}
	big := strings.Repeat("x", 70000)
	switch mode {
	case "ok-nocookie":
		send("200 OK", nil, "")
	case "login":
		send("200 OK", []string{"Cookie: ", "Kelso-Gw-Count: 1"}, "")
	case "ok-emptycookie":
		send("200 OK", []string{"Cookie: "}, "")
	case "ok-identity":
		send("200 OK", append([]string{"Cookie: app_session=from-auth", "Remote-User: visitor@example.com", "Remote-Email: visitor@example.com",
			"X-Forwarded-User: visitor@example.com"}, extra...), "")
	case "302":
		send("302 Found", []string{"Location: https://home.example.com/sign-in?app=gated", "Set-Cookie: a=1; Path=/; Secure", "Set-Cookie: b=2; Path=/; Secure",
			"Cookie: app_session=from-auth", "Remote-User: visitor@example.com", "X-Not-Listed: from-auth", "Content-Type: text/plain"}, "go sign in")
	case "401":
		send("401 Unauthorized", []string{`Www-Authenticate: Basic realm="x"`, "Set-Cookie: c=3; Path=/", "X-Not-Listed: from-auth", "Content-Type: text/plain"}, "not signed in")
	case "refused-token":
		send("401 Unauthorized", []string{"Kelso-Gw-Count: 1"}, "")
	case "lockdown":
		send("429 Too Many Requests", []string{"Kelso-Gw-Count: 0"}, "")
	case "429":
		send("429 Too Many Requests", []string{"Retry-After: 7"}, "")
	case "503":
		send("503 Service Unavailable", []string{"Retry-After: 1"}, "busy")
	case "big":
		send("200 OK", []string{"Remote-User: visitor@example.com"}, big)
	case "big-denied":
		send("401 Unauthorized", nil, big)
	}
}

func (s *rawServer) record(r rec) {
	s.mu.Lock()
	s.recs = append(s.recs, r)
	s.mu.Unlock()
}

type harness struct {
	t                                         *testing.T
	f                                         *Frontend
	visitors, redirect, admin, control, proxy string
	echo, echoTLS, main, adminSrv             *rawServer
	stop                                      func(context.Context)
	webClient                                 *http.Client
}

// newHarness runs a frontend on loopback, with no config yet. Visitors from
// loopback count as on the LAN unless a change says otherwise.
func newHarness(t *testing.T, change ...func(*Frontend)) *harness {
	cert, key, err := selfSigned("upstream")
	if err != nil {
		t.Fatal(err)
	}
	pair, err := tls.X509KeyPair(cert, key)
	if err != nil {
		t.Fatal(err)
	}
	h := &harness{t: t}
	h.echo = startRaw(t, "echo", nil)
	h.echoTLS = startRaw(t, "echo-tls", &tls.Config{Certificates: []tls.Certificate{pair}})
	h.main = startRaw(t, "main", nil)
	h.adminSrv = startRaw(t, "admin", nil)
	c, err := newCerts(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	h.f = newFrontend(testKey, h.main.url, h.adminSrv.url, c)
	h.f.gateways = map[netip.Addr]bool{}
	for _, ch := range change {
		ch(h.f)
	}
	var ls listeners
	for _, p := range []*net.Listener{&ls.redirect, &ls.visitors, &ls.admin, &ls.control} {
		if *p, err = net.Listen("tcp", "127.0.0.1:0"); err != nil {
			t.Fatal(err)
		}
	}
	h.redirect, h.visitors, h.admin, h.control = ls.redirect.Addr().String(), ls.visitors.Addr().String(), ls.admin.Addr().String(), ls.control.Addr().String()
	h.stop = h.f.serve(ls)
	// Give the proxy its own peer, distinct from the LAN visitor on loopback.
	proxy := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		r.RemoteAddr = sourcePeer + ":1234"
		h.f.serveVisitor(w, r)
	}))
	t.Cleanup(proxy.Close)
	h.proxy = proxy.Listener.Addr().String()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		h.stop(ctx)
	})
	return h
}

func closedPort(t *testing.T) string {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	ln.Close()
	return ln.Addr().String()
}

// baseline is the config Traefik had for testdata/traefik_baseline.json.
func (h *harness) baseline(extra ...hostDoc) configDoc {
	rev := int64(1)
	echo := h.echo.url.String()
	return configDoc{
		Revision: &rev, Domains: []domainDoc{{Name: "example.com", DNSToken: "test-token"}}, AuthHost: "home.example.com",
		Hosts: append([]hostDoc{
			{Host: "gated.example.com", App: "gated", Upstream: echo, Take: []string{"Remote-User", "Remote-Email"}},
			{Host: "open.example.com", App: "open", Upstream: echo},
			{Host: "lanonly.example.com", App: "lanonly", Upstream: echo},
			{Host: "paused.example.com", App: "paused", Upstream: echo, Paused: true},
			{Host: "down.example.com", App: "down", Upstream: "http://" + closedPort(h.t)},
			{Host: "tlsapp.example.com", App: "tlsapp", Upstream: h.echoTLS.url.String()},
		}, extra...),
	}
}

func (h *harness) push(doc any) (int, map[string]any) {
	h.t.Helper()
	return h.controlCall("PUT", "/config", doc)
}

func (h *harness) mustPush(doc any) {
	h.t.Helper()
	if code, body := h.push(doc); code != 200 {
		h.t.Fatalf("config refused: %d %v", code, body)
	}
}

func (h *harness) controlCall(method, path string, body any) (int, map[string]any) {
	h.t.Helper()
	var rd io.Reader
	switch b := body.(type) {
	case nil:
	case string:
		rd = strings.NewReader(b)
	default:
		j, _ := json.Marshal(b)
		rd = bytes.NewReader(j)
	}
	req, _ := http.NewRequest(method, "http://"+h.control+path, rd)
	req.Header.Set("Authorization", "Bearer "+testKey)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		h.t.Fatal(err)
	}
	defer resp.Body.Close()
	var out map[string]any
	json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out
}

// client sends any URL's requests to the visitors' listener.
func (h *harness) client(h2 bool) *http.Client {
	tr := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "tcp", h.visitors)
		},
		TLSClientConfig:    &tls.Config{InsecureSkipVerify: true},
		ForceAttemptHTTP2:  h2,
		DisableCompression: true,
	}
	if !h2 {
		tr.TLSNextProto = map[string]func(string, *tls.Conn) http.RoundTripper{}
	}
	return &http.Client{Transport: tr, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}

func (h *harness) get(url string, header ...string) (*http.Response, string) {
	h.t.Helper()
	req, _ := http.NewRequest("GET", url, nil)
	for i := 0; i < len(header); i += 2 {
		req.Header.Add(header[i], header[i+1])
	}
	resp, err := h.client(false).Do(req)
	if err != nil {
		h.t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	return resp, string(body)
}

// exchange sends raw bytes to a listener
// and reads one response's head.
func (h *harness) exchange(listener string, sni *string, raw string) (*http.Response, tls.ConnectionState, net.Conn, *bufio.Reader) {
	h.t.Helper()
	addr := map[string]string{"visitors": h.visitors, "admin": h.admin, "redirect": h.redirect}[listener]
	if listener == "drop" || listener == "source" {
		addr = h.proxy
	}
	c, err := net.Dial("tcp", addr)
	if err != nil {
		h.t.Fatal(err)
	}
	h.t.Cleanup(func() { c.Close() })
	var state tls.ConnectionState
	if listener != "redirect" {
		conf := &tls.Config{InsecureSkipVerify: true}
		if sni != nil {
			conf.ServerName = *sni
		}
		tc := tls.Client(c, conf)
		if err := tc.Handshake(); err != nil {
			h.t.Fatalf("handshake: %v", err)
		}
		c, state = tc, tc.ConnectionState()
	}
	c.SetDeadline(time.Now().Add(10 * time.Second))
	if _, err := io.WriteString(c, raw); err != nil {
		h.t.Fatal(err)
	}
	br := bufio.NewReader(c)
	resp, err := http.ReadResponse(br, nil)
	if listener == "drop" {
		if err != io.ErrUnexpectedEOF && err != io.EOF {
			h.t.Fatalf("expected a dropped connection, got %v, %v", resp, err)
		}
		return nil, state, c, br
	}
	if err != nil {
		h.t.Fatalf("reading the response to %q: %v", raw, err)
	}
	return resp, state, c, br
}

func headerOf(r rec, name string) []string {
	var out []string
	for _, l := range r.Headers {
		n, v, _ := strings.Cut(l, ":")
		if strings.EqualFold(n, name) {
			out = append(out, strings.TrimSpace(v))
		}
	}
	return out
}

func one(t *testing.T, s *rawServer) rec {
	t.Helper()
	recs := s.take()
	if len(recs) != 1 {
		t.Fatalf("%s got %d requests, want 1: %v", s.name, len(recs), recs)
	}
	return recs[0]
}

func TestOrigin(t *testing.T) {
	gw := netip.MustParseAddr("172.17.0.1")
	gateways := map[netip.Addr]bool{gw: true}
	for _, c := range []struct {
		peer     string
		gateways map[netip.Addr]bool
		header   string
		want     string
	}{
		{"192.168.1.20", gateways, "", "lan"},
		{"10.0.0.5", gateways, "", "lan"},
		{"127.0.0.1", gateways, "", "lan"},
		{"169.254.3.4", gateways, "", "lan"},
		{"fd00::5", gateways, "", "lan"},
		{"fe80::1", gateways, "", "lan"},
		{"fe80::2%eth0", map[netip.Addr]bool{netip.MustParseAddr("fe80::2"): true}, "", "internet"},
		{"::1", gateways, "", "lan"},
		{"::ffff:192.168.1.20", gateways, "", "lan"},
		{"203.0.113.9", gateways, "", "internet"},
		{"2001:db8::1", gateways, "", "internet"},
		{"172.17.0.1", gateways, "", "internet"},
		{"::ffff:172.17.0.1", gateways, "", "internet"},
		{"192.168.1.20", nil, "", "internet"},
		{"192.168.1.20", gateways, "CF-Connecting-IP", "internet"},
		{"192.168.1.20", gateways, "Cf-Ray", "internet"},
		{"192.168.1.20", gateways, "CDN-Loop", "internet"},
		{"192.168.1.20", gateways, "True-Client-IP", "internet"},
		{"192.168.1.20", gateways, "Forwarded", "internet"},
		{"192.168.1.20", gateways, "Via", "internet"},
		{"192.168.1.20", gateways, "X-Forwarded-For", "internet"},
		{"192.168.1.20", gateways, "X-Real-IP", "internet"},
		{"192.168.1.20", gateways, "x_forwarded_for", "internet"},
		{"192.168.1.20", gateways, "X-Forwarded-Host", "lan"},
	} {
		f := &Frontend{gateways: c.gateways}
		h := http.Header{}
		if c.header != "" {
			h[c.header] = []string{"1"}
		}
		peer := peerAddr(netip.AddrPortFrom(netip.MustParseAddr(c.peer), 1).String())
		if got := f.origin(peer, h, nil); got != c.want {
			t.Errorf("%s with %q: %s, want %s", c.peer, c.header, got, c.want)
		}
	}
	rt := &routing{localSubnets: []netip.Prefix{netip.MustParsePrefix("100.64.0.0/10"), netip.MustParsePrefix("2001:db8:42::/48")}}
	for _, c := range []struct {
		peer     string
		gateways map[netip.Addr]bool
		header   string
		want     string
	}{
		{"100.64.1.5", gateways, "", "lan"},
		{"2001:db8:42::9", gateways, "", "lan"},
		{"100.64.1.5", gateways, "X-Forwarded-For", "internet"},
		{"100.64.1.5", map[netip.Addr]bool{netip.MustParseAddr("100.64.1.5"): true}, "", "internet"},
		{"100.64.1.5", nil, "", "internet"},
		{"203.0.113.9", gateways, "", "internet"},
	} {
		f := &Frontend{gateways: c.gateways}
		h := http.Header{}
		if c.header != "" {
			h[c.header] = []string{"1"}
		}
		peer := peerAddr(netip.AddrPortFrom(netip.MustParseAddr(c.peer), 1).String())
		if got := f.origin(peer, h, rt); got != c.want {
			t.Errorf("extra local %s with %q: %s, want %s", c.peer, c.header, got, c.want)
		}
	}
	for _, c := range []struct {
		peer     string
		gateways map[netip.Addr]bool
		want     bool
	}{
		{"203.0.113.9", gateways, true},
		{"172.17.0.1", gateways, false},
		{"fe80::2%eth0", map[netip.Addr]bool{netip.MustParseAddr("fe80::2"): true}, false},
		{"203.0.113.9", nil, true},
		{"192.168.1.20", nil, false},
	} {
		f := &Frontend{gateways: c.gateways}
		if got := f.attributable(peerAddr(netip.AddrPortFrom(netip.MustParseAddr(c.peer), 1).String())); got != c.want {
			t.Errorf("attributable(%s): %v, want %v", c.peer, got, c.want)
		}
	}

	v4 := "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\nCHECKSUM\neth0\t00000000\t010011AC\t0003\t0\t0\t0\t00000000\neth0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\n"
	v6 := "00000000000000000000000000000000 00 00000000000000000000000000000000 00 fd000000000000000000000000000001 00000400 00000000 00000000 00000003 eth0\n" +
		"fd000000000000000000000000000000 40 00000000000000000000000000000000 00 00000000000000000000000000000000 00000100 00000000 00000000 00000001 eth0\n"
	got := parseGateways(v4, v6)
	if len(got) != 2 || !got[gw] || !got[netip.MustParseAddr("fd00::1")] {
		t.Errorf("parseGateways: %v", got)
	}
	onLinkOnly := "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\neth0\t000018AC\t00000000\t0001\t0\t0\t0\t0000FFFF\n"
	onLinkDefault := "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\neth0\t00000000\t00000000\t0001\t0\t0\t0\t00000000\n"
	for _, table := range []string{onLinkOnly, onLinkDefault} {
		if got := parseGateways(table, v6); got != nil {
			t.Errorf("no default gateway gave %v, so every private peer would be on the LAN", got)
		}
	}
}

func TestInternetVisitorsRefused(t *testing.T) {
	h := newHarness(t, func(f *Frontend) { f.gateways = nil })
	doc := h.baseline()
	h.mustPush(doc)
	for _, host := range []string{"open.example.com", "home.example.com"} {
		resp, body := h.get("https://" + host + "/")
		if resp.StatusCode != 403 || body != "Forbidden\n" {
			t.Errorf("%s: %d %q", host, resp.StatusCode, body)
		}
	}
	if resp, body := h.get("https://open.example.com/", "CF-Ray", "8f00-AMS"); resp.StatusCode != 403 || body != "Forbidden\n" {
		t.Errorf("through Cloudflare without the server name: %d %q", resp.StatusCode, body)
	}
	if n := len(h.echo.take()) + len(h.main.take()); n != 0 {
		t.Errorf("%d requests went past the refusal", n)
	}
	doc.Hosts[1].Internet = true
	h.mustPush(doc)
	if resp, _ := h.get("https://open.example.com/"); resp.StatusCode != 200 {
		t.Errorf("with Internet on and an offered host: %d", resp.StatusCode)
	}
	for _, hdr := range [][2]string{
		{"CF-Ray", "8f00-AMS"},
		{"CF-Connecting-IP", "203.0.113.7"},
		{"cf_connecting_ip", "203.0.113.7"},
		{"True-Client-IP", "203.0.113.7"},
		{"X-Forwarded-For", "203.0.113.7"},
		{"x_forwarded_for", "203.0.113.7"},
		{"X-Real-IP", "203.0.113.7"},
		{"Forwarded", "for=203.0.113.7"},
	} {
		if resp, body := h.get("https://open.example.com/", hdr[0], hdr[1]); resp.StatusCode != 403 || body != "Forbidden\n" {
			t.Errorf("direct with %s: %d %q", hdr[0], resp.StatusCode, body)
		}
	}
	if e := h.recentFor("/"); e["refusal"] != "untrusted-proxy" {
		t.Errorf("untrusted proxy recorded as %v", e)
	}
	r := one(t, h.echo)
	if !slices.Equal(headerOf(r, "Kelso-Gw-Origin"), nil) {
		t.Errorf("an app got the origin: %v", r.Headers)
	}
	if auth := one(t, h.main); auth.Server != "auth" {
		t.Fatalf("public route skipped authorization: %v", auth)
	}
	h.get("https://home.example.com/", "Kelso-Gw-Origin", "lan", "Kelso_Gw_Via", "relay")
	r = one(t, h.main)
	if got := [][]string{headerOf(r, "Kelso-Gw-Origin"), headerOf(r, "Kelso-Gw-Via"), headerOf(r, "Kelso_Gw_Via")}; fmt.Sprint(got) != "[[internet] [direct] []]" {
		t.Errorf("the controller got origin, via: %v", got)
	}
	doc.InternetOff = true
	h.mustPush(doc)
	for _, host := range []string{"open.example.com", "home.example.com"} {
		if resp, body := h.get("https://" + host + "/"); resp.StatusCode != 403 || body != "Forbidden\n" {
			t.Errorf("%s with internet_off: %d %q", host, resp.StatusCode, body)
		}
	}
}

func TestVisitorCopiesRemoved(t *testing.T) {
	h := newHarness(t)
	doc := h.baseline()
	doc.Hosts[0].Internet = true
	h.mustPush(doc)
	spoofs := []string{
		"x_FORWARDED_host", "X-Forwarded-Proto",
		"Kelso-Gw-Origin", "kelso_gw_via", "Kelso-Gw-Admin",
		"Kelso-Gw-Source", "kelso_gw_visitor", "Kelso-Gw-Login", "Kelso-Gw-Count",
		"KELSO-GW-PUBLIC", "Remote-User", "remote_user", "REMOTE_EMAIL",
		"CDN-Loop", "Via",
	}
	var raw strings.Builder
	raw.WriteString("GET /fa/ok-identity/x HTTP/1.1\r\nHost: gated.example.com\r\n")
	for _, s := range spoofs {
		raw.WriteString(s + ": spoof\r\nX_App_Header: kept\r\n")
	}
	raw.WriteString("Connection: close\r\n\r\n")
	sni := "gated.example.com"
	if resp, _, _, _ := h.exchange("visitors", &sni, raw.String()); resp.StatusCode != 200 {
		t.Fatalf("status %d", resp.StatusCode)
	}
	for _, r := range []rec{one(t, h.echo), one(t, h.main)} {
		for _, l := range r.Headers {
			if strings.Contains(l, "spoof") {
				t.Errorf("%s got %q", r.Server, l)
			}
		}
		if len(headerOf(r, "X_App_Header")) == 0 {
			t.Errorf("%s lost an underscored header outside the stripped families", r.Server)
		}
		for name, want := range map[string]string{"X-Forwarded-For": "127.0.0.1", "X-Real-Ip": "127.0.0.1", "X-Forwarded-Host": "gated.example.com",
			"X-Forwarded-Proto": "https", "X-Forwarded-Port": "443", "Kelso-Gw-Public": "1"} {
			if got := headerOf(r, name); !slices.Equal(got, []string{want}) {
				t.Errorf("%s got %s %v, want %s", r.Server, name, got, want)
			}
		}
	}
}

func TestConnectionCannotRemoveOurs(t *testing.T) {
	h := newHarness(t)
	h.mustPush(h.baseline())
	named := "X-Forwarded-For, X-Real-Ip, X-Forwarded-Host, X-Forwarded-Proto, X-Forwarded-Port, Kelso-Gw-Public, Kelso-Gw-Origin, Kelso-Gw-Via, Remote-User, Cookie, X-Gone"
	raw := "GET /fa/ok-identity/x HTTP/1.1\r\nHost: gated.example.com\r\nCookie: visitor=1\r\nX-Gone: 1\r\nConnection: close, " + named + "\r\n\r\n"
	sni := "gated.example.com"
	h.exchange("visitors", &sni, raw)
	app, auth := one(t, h.echo), one(t, h.main)
	for _, c := range []struct {
		r          rec
		name, want string
	}{
		{app, "X-Forwarded-For", "127.0.0.1"}, {app, "X-Real-Ip", "127.0.0.1"}, {app, "X-Forwarded-Host", "gated.example.com"},
		{app, "X-Forwarded-Proto", "https"}, {app, "X-Forwarded-Port", "443"}, {app, "Kelso-Gw-Public", "1"},
		{app, "Remote-User", "visitor@example.com"}, {app, "Cookie", "app_session=from-auth"}, {app, "X-Gone", ""},
		{auth, "Kelso-Gw-Origin", "lan"}, {auth, "Kelso-Gw-Via", "direct"}, {auth, "X-Forwarded-For", "127.0.0.1"},
		{auth, "Cookie", ""}, {auth, "X-Gone", ""}, {auth, "Connection", ""},
	} {
		got := strings.Join(headerOf(c.r, c.name), ",")
		if got != c.want {
			t.Errorf("%s got %s %q, want %q", c.r.Server, c.name, got, c.want)
		}
	}
}

func TestOnlyWebsocketsSwitchProtocols(t *testing.T) {
	h := newHarness(t)
	h.mustPush(h.baseline())
	sni := "open.example.com"
	for _, upgrade := range []string{"h2c", "websocket, h2c", "TLS/1.2"} {
		resp, _, _, _ := h.exchange("visitors", &sni, "GET / HTTP/1.1\r\nHost: open.example.com\r\nConnection: Upgrade\r\n"+
			"Upgrade: "+upgrade+"\r\nHTTP2-Settings: AAMAAABkAAQAoAAAAAIAAAAA\r\n\r\n")
		got := one(t, h.echo)
		if resp.StatusCode != 200 || headerOf(got, "Upgrade") != nil || headerOf(got, "Connection") != nil || headerOf(got, "HTTP2-Settings") != nil {
			t.Errorf("%s: %d, and the app got %v", upgrade, resp.StatusCode, got.Headers)
		}
	}
}

func TestCookieByAuthAnswer(t *testing.T) {
	h := newHarness(t)
	// Mealie's bundle names X-Forwarded-User, a header the frontend does not set.
	h.mustPush(h.baseline(hostDoc{Host: "mealie.example.com", App: "mealie", Upstream: h.echo.url.String(), Take: []string{"X-Forwarded-User"}}))
	for _, c := range []struct {
		host, mode, cookie, name, user string
	}{
		{"gated", "ok-nocookie", "", "Remote-User", ""},
		{"gated", "ok-emptycookie", "", "Remote-User", ""},
		{"gated", "ok-identity", "app_session=from-auth", "Remote-User", "visitor@example.com"},
		{"lanonly", "ok-nocookie", "", "Remote-User", "mallory"},
		{"lanonly", "ok-identity", "app_session=from-auth", "Remote-User", "mallory"},
		{"mealie", "ok-nocookie", "", "X-Forwarded-User", ""},
		{"mealie", "ok-identity", "app_session=from-auth", "X-Forwarded-User", "visitor@example.com"},
	} {
		resp, _ := h.get("https://"+c.host+".example.com/fa/"+c.mode+"/p", "Cookie", "__Host-kelso_gw_admin=secret; __Host-kelso_gw_host=tok; __Host-kelso_gw_state=state; __Host-kelso_gw=session; app_session=orig", c.name, "mallory")
		h.main.take()
		app := one(t, h.echo)
		if resp.StatusCode != 200 || strings.Join(headerOf(app, "Cookie"), ";") != c.cookie || strings.Join(headerOf(app, c.name), ",") != c.user {
			t.Errorf("%s %s: %d, cookie %q, user %q", c.host, c.mode, resp.StatusCode, headerOf(app, "Cookie"), headerOf(app, c.name))
		}
		if v := headerOf(app, "X-Not-Listed"); v != nil {
			t.Errorf("%s %s: an unlisted answer header reached the app", c.host, c.mode)
		}
		if v := resp.Header.Values("Set-Cookie"); v != nil {
			t.Errorf("%s %s: the answer's Set-Cookie reached the visitor: %v", c.host, c.mode, v)
		}
	}
}

func TestAuthDenials(t *testing.T) {
	h := newHarness(t)
	h.mustPush(h.baseline())
	for _, c := range []struct {
		mode   string
		status int
		header http.Header
		body   string
	}{
		{"302", 302, http.Header{"Location": {"https://home.example.com/sign-in?app=gated"}, "Set-Cookie": {"a=1; Path=/; Secure", "b=2; Path=/; Secure"},
			"X-Not-Listed": {"from-auth"}, "Content-Type": {"text/plain"}}, "go sign in"},
		{"429", 429, http.Header{"Retry-After": {"7"}}, ""},
		{"503", 503, http.Header{"Retry-After": {"1"}}, "busy"},
		{"big-denied", 401, http.Header{}, strings.Repeat("x", authBodyLimit)},
	} {
		resp, body := h.get("https://gated.example.com/fa/"+c.mode+"/p", "Cookie", "c=1")
		h.main.take()
		got := resp.Header.Clone()
		got.Del("Date")
		got.Del("Content-Length")
		if resp.StatusCode != c.status || body != c.body || fmt.Sprint(got) != fmt.Sprint(c.header) {
			t.Errorf("%s: %d %v %d bytes", c.mode, resp.StatusCode, got, len(body))
		}
		if n := len(h.echo.take()); n != 0 {
			t.Errorf("%s: the app was called", c.mode)
		}
	}
}

func TestAuthUnreachable(t *testing.T) {
	h := newHarness(t, func(f *Frontend) { f.controller = &url.URL{Scheme: "http", Host: closedPort(t)} })
	h.mustPush(h.baseline())
	for _, host := range []string{"gated", "lanonly"} {
		if resp, _ := h.get("https://" + host + ".example.com/"); resp.StatusCode != 502 {
			t.Errorf("%s: %d", host, resp.StatusCode)
		}
	}
	if n := len(h.echo.take()); n != 0 {
		t.Errorf("the app was called %d times", n)
	}
}

func TestRecentAcrossRouteRestart(t *testing.T) {
	h := newHarness(t)
	doc := h.baseline()
	h.mustPush(doc)
	h.get("https://open.example.com/")
	sent := func() any {
		_, snapshot := h.controlCall("GET", "/recent", nil)
		return snapshot["sent"].(map[string]any)["open.example.com"]
	}
	before := sent()
	if before.(float64) <= 0 {
		t.Fatal("no bytes sent")
	}
	hosts := doc.Hosts
	doc.Hosts = nil
	*doc.Revision++
	h.mustPush(doc)
	if sent() != nil {
		t.Error("removed route still visible")
	}
	doc.Hosts = hosts
	*doc.Revision++
	h.mustPush(doc)
	if sent() != before {
		t.Error("restart reset the byte counter")
	}
}

func TestStreamsThroughAuth(t *testing.T) {
	t.Parallel()
	h := newHarness(t)
	h.echo.tick = 300 * time.Millisecond
	h.mustPush(h.baseline())
	sni := "gated.example.com"

	resp, _, c, br := h.exchange("visitors", &sni, "GET /fa/ok-identity/ws HTTP/1.1\r\nHost: gated.example.com\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"+
		"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\nCookie: __Host-kelso_gw_host=tok\r\n\r\n")
	if resp.StatusCode != 101 {
		t.Fatalf("websocket: %d", resp.StatusCode)
	}
	if ws := h.recentFor("/fa/ok-identity/ws"); ws == nil || ws["status"] != 101.0 {
		t.Errorf("an open websocket is not in /recent: %v", ws)
	}
	io.WriteString(c, "frame")
	got := make([]byte, 5)
	if _, err := io.ReadFull(br, got); err != nil || string(got) != "frame" {
		t.Errorf("websocket echoed %q, %v", got, err)
	}
	c.Close()
	app := one(t, h.echo)
	if !slices.Equal(headerOf(app, "Remote-User"), []string{"visitor@example.com"}) || !slices.Equal(headerOf(app, "Upgrade"), []string{"websocket"}) {
		t.Errorf("websocket app request: %v", app.Headers)
	}
	h.main.take()

	resp, _, _, _ = h.exchange("visitors", &sni, "GET /fa/ok-identity/sse HTTP/1.1\r\nHost: gated.example.com\r\nConnection: close\r\n\r\n")
	events := bufio.NewReader(resp.Body)
	start := time.Now()
	var arrivals []time.Duration
	var previous float64
	for range 3 {
		if _, err := events.ReadString('\n'); err != nil {
			t.Fatal(err)
		}
		events.ReadString('\n')
		arrivals = append(arrivals, time.Since(start))
		_, snapshot := h.controlCall("GET", "/recent", nil)
		sent := snapshot["sent"].(map[string]any)[sni].(float64)
		if sent <= previous {
			t.Errorf("stream byte counter did not advance: %v to %v", previous, sent)
		}
		previous = sent
		if len(arrivals) == 1 && h.recentFor("/fa/ok-identity/sse") == nil {
			t.Error("a stream is not in /recent while it runs")
		}
	}
	if arrivals[1]-arrivals[0] < 200*time.Millisecond || arrivals[2]-arrivals[1] < 200*time.Millisecond {
		t.Errorf("events arrived together: %v", arrivals)
	}
}

// recentFor finds the newest /recent entry for path.
func (h *harness) recentFor(path string) map[string]any {
	_, out := h.controlCall("GET", "/recent", nil)
	reqs, _ := out["requests"].([]any)
	for _, r := range slices.Backward(reqs) {
		if m := r.(map[string]any); m["path"] == path {
			return m
		}
	}
	return nil
}

// Request trailers would get past the header scrubbing, so none are passed on.
func TestRequestTrailersDropped(t *testing.T) {
	h := newHarness(t)
	h.mustPush(h.baseline())
	for _, c := range []struct {
		host string
		got  *rawServer
	}{{"gated.example.com", h.echo}, {"open.example.com", h.echo}, {"home.example.com", h.main}} {
		h.exchange("visitors", &c.host, "POST /fa/ok-identity/x HTTP/1.1\r\nHost: "+c.host+"\r\nTransfer-Encoding: chunked\r\n"+
			"Trailer: Remote-User, X-Forwarded-For, Kelso-Gw-Origin\r\nConnection: close\r\n\r\n"+
			"5\r\nhello\r\n0\r\nRemote-User: admin\r\nX-Forwarded-For: 10.0.0.1\r\nKelso-Gw-Origin: lan\r\n\r\n")
		var r rec
		for _, got := range c.got.take() {
			if got.Server != "auth" {
				r = got
			}
		}
		if r.Body != "hello" || r.Trailers != nil || headerOf(r, "Trailer") != nil {
			t.Errorf("%s got %q, trailers %v, headers %v", c.host, r.Body, r.Trailers, r.Headers)
		}
		h.main.take()
	}
}

func TestLargeBodiesStream(t *testing.T) {
	t.Parallel()
	const piece = 1 << 20
	received := make(chan struct{})
	sent := make(chan struct{})
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "POST" {
			io.ReadFull(r.Body, make([]byte, piece))
			close(received)
			n, _ := io.Copy(io.Discard, r.Body)
			fmt.Fprint(w, n+piece)
			return
		}
		w.Write(make([]byte, piece))
		w.(http.Flusher).Flush()
		<-sent
		w.Write(make([]byte, 64*piece))
	}))
	defer up.Close()
	h := newHarness(t)
	h.mustPush(h.baseline(hostDoc{Host: "big.example.com", App: "big", Upstream: up.URL}))

	pr, pw := io.Pipe()
	go func() {
		pw.Write(make([]byte, piece))
		select {
		case <-received:
		case <-time.After(5 * time.Second):
			pw.CloseWithError(fmt.Errorf("the app did not see the first megabyte before the rest was sent"))
			return
		}
		for range 64 {
			pw.Write(make([]byte, piece))
		}
		pw.Close()
	}()
	resp, err := h.client(false).Post("https://big.example.com/up", "application/octet-stream", pr)
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if string(body) != strconv.Itoa(65*piece) {
		t.Errorf("upload: %q", body)
	}

	resp, err = h.client(true).Get("https://big.example.com/down")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if _, err := io.ReadFull(resp.Body, make([]byte, piece)); err != nil {
		t.Fatal(err)
	}
	close(sent)
	if n, _ := io.Copy(io.Discard, resp.Body); n != 64*piece {
		t.Errorf("download: %d more bytes", n)
	}
}

func TestQueryAndPathByteForByte(t *testing.T) {
	h := newHarness(t)
	h.mustPush(h.baseline())
	sni := "gated.example.com"
	for _, target := range []string{
		"/a;b//c/../%2e%41?x=1;y=2&z=%zz&w=a;b", "/a|b", "/a^b", "/caf\u00e9", "/a{b}`\"", "/a#frag", "/a%7Cb?q=a|b", "//c",
	} {
		h.exchange("visitors", &sni, "GET "+target+" HTTP/1.1\r\nHost: gated.example.com\r\nConnection: close\r\n\r\n")
		if app := one(t, h.echo); app.RequestLine != "GET "+target+" HTTP/1.1" {
			t.Errorf("the app got %q", app.RequestLine)
		}
		if auth := one(t, h.main); !slices.Equal(headerOf(auth, "X-Forwarded-Uri"), []string{target}) {
			t.Errorf("auth got %v", headerOf(auth, "X-Forwarded-Uri"))
		}
	}
	resp, _, _, _ := h.exchange("visitors", &sni, "GET //a|b HTTP/1.1\r\nHost: gated.example.com\r\nConnection: close\r\n\r\n")
	if n := len(h.echo.take()) + len(h.main.take()); resp.StatusCode != 400 || n != 0 {
		t.Errorf("a // target Go would re-encode: %d, %d requests passed on", resp.StatusCode, n)
	}
}

func TestConfigValidation(t *testing.T) {
	t.Parallel()
	h := newHarness(t)
	good := h.baseline()
	h.mustPush(good)
	edit := func(change func(*configDoc)) configDoc {
		var c configDoc
		b, _ := json.Marshal(good)
		json.Unmarshal(b, &c)
		rev := int64(2)
		c.Revision = &rev
		change(&c)
		return c
	}
	for _, c := range []struct {
		doc  any
		want string
	}{
		{`{"revision": 2, "domains": [{"name": "example.com", "dns_token": "t"}], "auth_host": "home.example.com", "hosts": [], "relays": []}`, `unknown field "relays"`},
		{`{"revision": 2, "domains": [{"name": "example.com", "dns_token": "t"}], "auth_host": "home.example.com", "hosts": [{"host": "a.example.com", "app": "a", "upstream": "http://x:1", "extra": 1}]}`, `unknown field "extra"`},
		{`{"domains": [{"name": "example.com", "dns_token": "t"}], "auth_host": "home.example.com", "hosts": []}`, "revision"},
		{`{"revision": 2} {}`, "more than one"},
		{`{"revision": 2}}`, "more than one"},
		{`not json`, "not a document"},
		{edit(func(c *configDoc) { c.Domains[0].Name = "other.com" }), "not under a domain of this gateway"},
		{edit(func(c *configDoc) { c.Domains = append(c.Domains, c.Domains[0]) }), "more than once"},
		{edit(func(c *configDoc) { c.Domains[0].Name = "Example.com" }), "lower-case domain name"},
		{edit(func(c *configDoc) { c.Domains[0].DNSToken = "" }), "no DNS token"},
		{edit(func(c *configDoc) { c.AuthHost = "home.other.com" }), "not under a domain of this gateway"},
		{edit(func(c *configDoc) {
			c.Domains = append(c.Domains, domainDoc{Name: "other.com", DNSToken: "t"})
			c.Hosts[0].Host = "gated.other.com"
		}), "not in the sign-in host's domain"},
		{edit(func(c *configDoc) { c.AuthHost = "" }), "not in the sign-in host's domain"},
		{edit(func(c *configDoc) { c.Hosts[0].Host = "Gated.example.com" }), "lower-case"},
		{edit(func(c *configDoc) { c.Hosts[0].Host = "a..example.com" }), "lower-case"},
		{edit(func(c *configDoc) { c.Hosts[1].Host = c.Hosts[0].Host }), "more than once"},
		{edit(func(c *configDoc) { c.Hosts[1].Host = "home.example.com" }), "more than once"},
		{edit(func(c *configDoc) { c.Hosts[0].App = "" }), "no app"},
		{edit(func(c *configDoc) { c.Hosts[0].Upstream = "ftp://x:1" }), "http or https"},
		{edit(func(c *configDoc) { c.Hosts[0].Upstream = "http://x:1/base" }), "no path"},
		{edit(func(c *configDoc) { c.Hosts[0].Upstream = "" }), "http or https"},
		{edit(func(c *configDoc) { c.Hosts[0].Take = []string{"X-Forwarded-Host"} }), "sets itself"},
		{edit(func(c *configDoc) { c.Hosts[0].Take = []string{"Cookie"} }), "sets itself"},
		{edit(func(c *configDoc) { c.Hosts[0].Take = []string{"Remote User"} }), "not a header name"},
		{edit(func(c *configDoc) {
			c.Relay = &relayConfig{relayDoc: relayDoc{Address: "relay.example.net:4443", Key: relayKey}}
		}), "expected IPv4"},
		{edit(func(c *configDoc) {
			c.Relay = &relayConfig{relayDoc: relayDoc{Address: "192.0.2.1:4443", Key: "short"}}
		}), "32 characters"},
		{edit(func(c *configDoc) {
			c.Connectors = []connectorDoc{{Name: "cf", ServerName: "short.example.com", AddressHeader: "CF-Connecting-IP"}}
		}), "one random label"},
		{edit(func(c *configDoc) {
			c.Connectors = []connectorDoc{{Name: "cf", ServerName: "a." + serverName, AddressHeader: "CF-Connecting-IP"}}
		}), "one random label"},
		{edit(func(c *configDoc) {
			c.Hosts[1].Host = serverName
			c.Connectors = []connectorDoc{{Name: "cf", ServerName: serverName, Peer: sourcePeer, AddressHeader: "CF-Connecting-IP"}}
		}), "used by a route"},
		{edit(func(c *configDoc) {
			c.Connectors = []connectorDoc{{Name: "cf", ServerName: serverName, Peer: sourcePeer, AddressHeader: "CF-Connecting-IP"}, {Name: "cf", ServerName: "x" + serverName, AddressHeader: "CF-Connecting-IP"}}
		}), "more than once"},
		{edit(func(c *configDoc) {
			c.Connectors = []connectorDoc{{Name: "cf", ServerName: serverName, Peer: "10.0.0.0/8", AddressHeader: "X-Visitor"}}
		}), "one peer IP"},
		{edit(func(c *configDoc) {
			c.Connectors = []connectorDoc{{Name: "edge", ServerName: serverName, Peer: sourcePeer, AddressHeader: "Sec-Fetch-Mode"}}
		}), "dedicated visitor IP header"},
		{edit(func(c *configDoc) {
			c.LocalSubnets = []string{"not-a-cidr"}
		}), "local_subnets"},
		{edit(func(c *configDoc) {
			c.Connectors = []connectorDoc{{Name: "cf", ServerName: serverName, Peer: sourcePeer, AddressHeader: "CF Connecting IP"}}
		}), "not a header name"},
		{edit(func(c *configDoc) {
			c.Rules = []ruleDoc{{ID: "lockdown-0", When: whenDoc{Hosts: []string{"open.example.com"}}}}
		}), "reserved for lockdowns"},
		{edit(func(c *configDoc) { c.Rules = []ruleDoc{{ID: "r-1"}} }), `rule "r-1": a rule needs at least one condition`},
		{edit(func(c *configDoc) {
			c.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{Addresses: []string{"203.0.113.300"}}}}
		}), `rule "r-1": address`},
		{edit(func(c *configDoc) { c.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{Addresses: make([]string, 257)}}} }), "limit of 256"},
		{edit(func(c *configDoc) {
			c.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{Hosts: []string{"Open.example.com"}}}}
		}), "lower-case"},
		{edit(func(c *configDoc) { c.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{Methods: []string{"post"}}}} }), "in capitals"},
		{edit(func(c *configDoc) { c.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{Path: "/wp-"}}} }), "path_is"},
		{edit(func(c *configDoc) { c.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{PathIs: "exact", UserAgent: "x"}}} }), "path_is needs a path"},
		{edit(func(c *configDoc) {
			c.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{UserAgent: strings.Repeat("u", 201)}}}
		}), "200 characters"},
		{edit(func(c *configDoc) {
			c.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{UserAgent: "x"}}, {ID: "r-1", When: whenDoc{UserAgent: "y"}}}
		}), `rule "r-1" appears more than once`},
		{edit(func(c *configDoc) { c.Rules = slices.Repeat([]ruleDoc{{When: whenDoc{UserAgent: "x"}}}, 201) }), "limit of 200"},
		{`{"revision": 2, "domains": [{"name": "example.com", "dns_token": "t"}], "auth_host": "home.example.com", "hosts": [], "rules": [{"id": "r-1", "when": {"headers": ["X"]}}]}`, `unknown field "headers"`},
		{`{"revision": 2, "domains": [{"name": "example.com", "dns_token": "t"}], "auth_host": "home.example.com", "hosts": [], "rules": [{"id": "r-1", "note": "", "when": {"user_agent": "x"}}]}`, `unknown field "note"`},
	} {
		code, body := h.push(c.doc)
		if msg, _ := body["error"].(string); code != 400 || !strings.Contains(msg, c.want) {
			t.Errorf("%v: %d %v, want an error with %q", c.doc, code, body, c.want)
		}
	}
	if _, status := h.controlCall("GET", "/status", nil); status["revision"] != 1.0 {
		t.Errorf("a refused config replaced revision 1: %v", status["revision"])
	}
	if code, body := h.push(edit(func(c *configDoc) {
		c.LocalSubnets = []string{"100.64.0.0/10", "fd7a:115c:a1e0::/48"}
		c.Hosts[3].Upstream = ""
		c.Relay = &relayConfig{relayDoc: relayDoc{Address: "192.0.2.1:4443", Key: relayKey}}
		c.Connectors = []connectorDoc{{Name: "cf", ServerName: serverName, Peer: sourcePeer, AddressHeader: "CF-Connecting-IP"}}
		c.Rules = []ruleDoc{{ID: "r-1", When: whenDoc{Addresses: []string{"203.0.113.7", "2001:db8::/32"}}, ExpiresAt: new(time.Now().Add(-time.Hour))}}
	})); code != 200 || body["revision"] != 2.0 {
		t.Errorf("a paused host without an upstream, a relay, a connector and an expired rule: %d %v", code, body)
	}
}

func TestConfigSwapUnderLoad(t *testing.T) {
	t.Parallel()
	h := newHarness(t)
	other := startRaw(t, "other", nil)
	docs := []configDoc{h.baseline(), h.baseline()}
	for i := range docs {
		rev := int64(i)
		docs[i].Revision = &rev
	}
	docs[1].Hosts[1].Upstream = other.url.String()
	h.mustPush(docs[0])

	var failures atomic.Int64
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	var wg sync.WaitGroup
	for range 8 {
		wg.Go(func() {
			c := h.client(false)
			for ctx.Err() == nil {
				resp, err := c.Get("https://open.example.com/load")
				if err != nil || resp.StatusCode != 200 {
					failures.Add(1)
				}
				if resp != nil {
					io.Copy(io.Discard, resp.Body)
					resp.Body.Close()
				}
			}
		})
	}
	pushes := 0
	for ctx.Err() == nil {
		h.mustPush(docs[pushes%2])
		pushes++
	}
	wg.Wait()
	if failures.Load() != 0 {
		t.Errorf("%d requests failed during %d swaps", failures.Load(), pushes)
	}
	if len(h.echo.take()) == 0 || len(other.take()) == 0 {
		t.Error("requests did not reach both revisions' upstreams")
	}
}

func TestBeforeConfig(t *testing.T) {
	h := newHarness(t)
	resp, body := h.get("https://open.example.com/")
	if resp.StatusCode != 503 || resp.Header.Get("Retry-After") == "" || body != startingPage+"\n" {
		t.Errorf("visitor before config: %d %v %q", resp.StatusCode, resp.Header, body)
	}
	adminWorks := func(when string) {
		resp, state, _, _ := h.exchange("admin", nil, "GET /x HTTP/1.1\r\nHost: proxy:8443\r\nKelso-Gw-Admin: guess\r\nKelso_Gw_Admin: guess\r\nkelso_gw_public: yes\r\nConnection: close\r\n\r\n")
		admin := one(t, h.adminSrv)
		if resp.StatusCode != 200 || !slices.Equal(headerOf(admin, "Kelso-Gw-Admin"), []string{testKey}) || headerOf(admin, "Kelso_Gw_Admin") != nil ||
			!slices.Equal(headerOf(admin, "Kelso-Gw-Public"), []string{"1"}) || headerOf(admin, "Kelso-Gw-Origin") != nil {
			t.Errorf("admin %s: %d %v", when, resp.StatusCode, admin.Headers)
		}
		if cn := state.PeerCertificates[0].Subject.CommonName; cn != "Kelso Gateway admin" {
			t.Errorf("admin certificate %s: %q", when, cn)
		}
	}
	adminWorks("before any config")
	if code, _ := h.push(`{"revision": 0, "auth_host": "home.nope.com"}`); code != 400 {
		t.Errorf("a config with a name under no domain: %d", code)
	}
	adminWorks("after a refused config")
	if resp, _ := h.get("https://open.example.com/"); resp.StatusCode != 503 {
		t.Errorf("visitor after a refused config: %d", resp.StatusCode)
	}
}

// A route whose upstream is the admin listener must not publish the admin
// page: the admin service refuses anything carrying the 443 marker.
func TestControllerBodiesAreBounded(t *testing.T) {
	t.Parallel()
	h := newHarness(t)
	h.mustPush(h.baseline())
	for _, c := range []struct {
		url  string
		size int
		sent bool // with a Content-Length
		want int
	}{
		{"https://home.example.com/sign-in", controllerBodyLimit, true, 200},
		{"https://home.example.com/sign-in", controllerBodyLimit + 1, true, 413},
		{"https://home.example.com/sign-in", 4 << 20, false, 413},
		{"https://gated.example.com/.kelso/x", controllerBodyLimit + 1, true, 413},
		{"https://open.example.com/up", 4 << 20, true, 200},
	} {
		var body io.Reader = bytes.NewReader(make([]byte, c.size))
		if !c.sent {
			body = io.MultiReader(body)
		}
		resp, err := h.client(false).Post(c.url, "application/octet-stream", body)
		if err != nil {
			t.Errorf("%s with %d bytes: %v", c.url, c.size, err)
			continue
		}
		resp.Body.Close()
		if resp.StatusCode != c.want {
			t.Errorf("%s with %d bytes: status %d, want %d", c.url, c.size, resp.StatusCode, c.want)
		}
	}
	raw := fmt.Sprintf("POST /admin/sign-in HTTP/1.1\r\nHost: proxy:8443\r\nContent-Length: %d\r\nConnection: close\r\n\r\n", controllerBodyLimit+1)
	if resp, _, _, _ := h.exchange("admin", nil, raw); resp.StatusCode != 413 {
		t.Errorf("the admin listener: status %d, want 413", resp.StatusCode)
	}
}

func TestRouteToTheAdminListenerKeepsTheMarker(t *testing.T) {
	h := newHarness(t)
	h.mustPush(h.baseline(hostDoc{Host: "gwadmin.example.com", App: "net.klso.kelso-gw", Upstream: "https://" + h.admin}))
	if resp, _ := h.get("https://gwadmin.example.com/admin/sign-in"); resp.StatusCode != 200 {
		t.Fatalf("status %d", resp.StatusCode)
	}
	admin := one(t, h.adminSrv)
	if !slices.Equal(headerOf(admin, "Kelso-Gw-Public"), []string{"1"}) {
		t.Errorf("the admin service got no marker: %v", admin.Headers)
	}
	h.exchange("admin", nil, "GET /x HTTP/1.1\r\nHost: proxy:8443\r\nConnection: close\r\n\r\n")
	if admin := one(t, h.adminSrv); headerOf(admin, "Kelso-Gw-Public") != nil {
		t.Errorf("a request straight to the admin listener got the marker: %v", admin.Headers)
	}
}

func TestControlNeedsTheLinkKey(t *testing.T) {
	t.Parallel()
	h := newHarness(t)
	for _, auth := range []string{"", "Bearer wrong", "Bearer " + testKey + "x", testKey} {
		req, _ := http.NewRequest("GET", "http://"+h.control+"/status", nil)
		if auth != "" {
			req.Header.Set("Authorization", auth)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != 401 {
			t.Errorf("%q: %d", auth, resp.StatusCode)
		}
	}
	code, status := h.controlCall("GET", "/status", nil)
	if code != 200 || status["revision"] != nil || status["instance"] == "" {
		t.Errorf("status: %d %v", code, status)
	}
}

func TestLoginDrain(t *testing.T) {
	tot := totals{limit: 3}
	e := entry{Time: time.Unix(123, 0), Client: "192.0.2.1", App: "app", Host: "admin.example.com", Method: "POST", Status: 401, routed: true}
	tot.add(&e)
	e.login = true
	tot.add(&e)
	batch, _, attempts := tot.drain("", "i")
	if len(attempts) != 1 || attempts[0] != (appLogin{123, "192.0.2.1", "app", "admin.example.com", 401, false, ""}) {
		t.Fatalf("blocked login: %v", attempts)
	}
	e.toApp, e.Status = true, 200
	tot.add(&e)
	_, _, attempts = tot.drain(batch, "i")
	if len(attempts) != 1 || !attempts[0].ToApp || attempts[0].Status != 200 {
		t.Fatalf("app login: %v", attempts)
	}
}

func TestDrain(t *testing.T) {
	t.Parallel()
	tot := totals{limit: 3}
	add := func(client, class string, n int) {
		for range n {
			tot.add(&entry{Client: client, Host: "a.example.com", App: "a", Status: map[string]int{"2xx": 200, "4xx": 404}[class], routed: true})
		}
	}
	sum := func(rows []countRow) map[string]int64 {
		out := map[string]int64{}
		for _, r := range rows {
			out[r.Client+" "+r.Class] += r.Count
		}
		return out
	}
	add("10.0.0.1", "2xx", 2)
	b1, rows, _ := tot.drain("", "i")
	if fmt.Sprint(sum(rows)) != "map[10.0.0.1 2xx:2]" {
		t.Errorf("first batch %v", rows)
	}
	add("10.0.0.1", "2xx", 1)
	b2, rows, _ := tot.drain("", "i")
	if b2 == b1 || fmt.Sprint(sum(rows)) != "map[10.0.0.1 2xx:3]" {
		t.Errorf("an unacknowledged batch did not come back: %s %v", b2, rows)
	}
	b3, rows, _ := tot.drain(b1, "i")
	if b3 != b2 || fmt.Sprint(sum(rows)) != "map[10.0.0.1 2xx:3]" {
		t.Errorf("a stale ack dropped counts: %s %v", b3, rows)
	}
	if b4, rows, _ := tot.drain(b2, "i"); b4 != "" || len(rows) != 0 {
		t.Errorf("after ack: %q %v", b4, rows)
	}
	add("10.0.0.1", "2xx", 1)
	add("10.0.0.2", "4xx", 1)
	add("10.0.0.3", "2xx", 1)
	add("10.0.0.4", "2xx", 2)
	add("10.0.0.5", "4xx", 1)
	_, rows, _ = tot.drain("", "i")
	if fmt.Sprint(sum(rows)) != "map[10.0.0.1 2xx:1 10.0.0.2 4xx:1 10.0.0.3 2xx:1 other 2xx:2 other 4xx:1]" {
		t.Errorf("past the cap: %v", sum(rows))
	}

	h := newHarness(t)
	h.mustPush(h.baseline())
	h.get("https://open.example.com/")
	h.get("https://nope.example.com/")
	code, out := h.controlCall("POST", "/drain", map[string]string{"ack": ""})
	b, _ := json.Marshal(out["rows"])
	if code != 200 || out["batch"] == "" || string(b) != `[{"app":"","class":"4xx","client":"127.0.0.1","count":1,"host":""},{"app":"open","class":"2xx","client":"127.0.0.1","count":1,"host":"open.example.com"}]` {
		t.Errorf("drain: %d %v %s", code, out["batch"], b)
	}
	if code, _ := h.controlCall("POST", "/drain", `{}`); code != 400 {
		t.Errorf("drain without ack: %d", code)
	}

	// A request still waiting on its app when stopping starts is ended after
	// 3 s, and counted before the frontend stops.
	hung := make(chan struct{})
	go func() {
		defer close(hung)
		if resp, err := h.client(false).Get("https://open.example.com/hang"); err == nil {
			resp.Body.Close()
		}
	}()
	for !slices.ContainsFunc(h.echo.take(), func(r rec) bool { return strings.Contains(r.RequestLine, "/hang") }) {
		time.Sleep(10 * time.Millisecond)
	}
	stopped := make(chan struct{})
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
		defer cancel()
		h.stop(ctx)
		close(stopped)
	}()
	time.Sleep(200 * time.Millisecond)
	select {
	case <-stopped:
		t.Fatal("stopped before the controller stored the counts")
	default:
	}
	if code, out := h.controlCall("POST", "/drain", map[string]any{"ack": out["batch"]}); code != 200 || out["batch"] != "" {
		t.Errorf("drain while stopping: %d %v", code, out)
	}
	<-hung
	time.Sleep(100 * time.Millisecond)
	code, out = h.controlCall("POST", "/drain", map[string]any{"ack": ""})
	if b, _ := json.Marshal(out["rows"]); code != 200 || !strings.Contains(string(b), `"app":"open","class":"5xx"`) {
		t.Errorf("drain after the hung request ended: %d %s", code, b)
	}
	h.controlCall("POST", "/drain", map[string]any{"ack": out["batch"]})
	select {
	case <-stopped:
	case <-time.After(time.Second):
		t.Error("still running after the counts were stored")
	}
}

func TestRecentHoldsNoQueryValues(t *testing.T) {
	h := newHarness(t)
	h.mustPush(h.baseline())
	long := strings.Repeat("n", 100)
	h.get("https://open.example.com/p?token=SECRET1&flag&x=1;y=SECRET2&token=SECRET3&" + long + "=SECRET4")
	h.get("https://gated.example.com/.kelso/callback/SECRET5?code=SECRET6", "User-Agent", strings.Repeat("u", 300))
	many := "a=SECRET7"
	for i := range 30 {
		many += fmt.Sprintf("&a=SECRET8&n%d=SECRET9", i)
	}
	h.get("https://open.example.com/many?" + many)
	_, out := h.controlCall("GET", "/recent", nil)
	b, _ := json.Marshal(out)
	if bytes.Contains(b, []byte("SECRET")) {
		t.Errorf("/recent holds a query value or a /.kelso/ path: %s", b)
	}
	reqs := out["requests"].([]any)
	first, second := reqs[0].(map[string]any), reqs[1].(map[string]any)
	if fmt.Sprint(first["query_names"]) != "[token flag x y "+long[:64]+"]" || first["path"] != "/p" || first["origin"] != "lan" || first["via"] != "direct" || first["app"] != "open" {
		t.Errorf("first entry: %v", first)
	}
	if second["path"] != "/.kelso/" || len(second["user_agent"].(string)) != 200 {
		t.Errorf("second entry: %v", second)
	}
	if n := len(reqs[len(reqs)-1].(map[string]any)["query_names"].([]any)); n != 20 {
		t.Errorf("%d query names kept", n)
	}
	if _, ok := first["id"]; ok {
		t.Error("unexpected request ID")
	}
	_, out = h.controlCall("GET", "/recent?limit=1", nil)
	if got := out["requests"].([]any); len(got) != 1 || got[0].(map[string]any)["path"] != "/many" {
		t.Errorf("latest request: %v", got)
	}
}

func TestCertificates(t *testing.T) {
	var calls atomic.Int64
	ca := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		http.Error(w, "down for maintenance", http.StatusInternalServerError)
	}))
	defer ca.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	// A certificate for the domain is already stored, as after a restart.
	storage := t.TempDir()
	issuer := (&certmagic.ACMEIssuer{CA: ca.URL + "/directory"}).IssuerKey()
	certPEM, keyPEM, err := selfSigned("*.example.com")
	if err != nil {
		t.Fatal(err)
	}
	for key, data := range map[string][]byte{
		certmagic.StorageKeys.SiteCert(issuer, "*.example.com"):       certPEM,
		certmagic.StorageKeys.SitePrivateKey(issuer, "*.example.com"): keyPEM,
		certmagic.StorageKeys.SiteMeta(issuer, "*.example.com"):       []byte(`{"sans": ["*.example.com"]}`),
	} {
		if err := (&certmagic.FileStorage{Path: storage}).Store(ctx, key, data); err != nil {
			t.Fatal(err)
		}
	}
	h := newHarness(t, func(f *Frontend) {
		f.certs.start(ctx, acmeSettings{email: "ops@example.com", ca: ca.URL + "/directory", storage: storage})
	})
	h.mustPush(h.baseline(hostDoc{Host: "a.b.example.com", App: "nested", Upstream: h.echo.url.String()}, hostDoc{Host: "c.b.example.com", App: "nested2", Upstream: h.echo.url.String()}))

	var certs []any
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(50 * time.Millisecond) {
		_, status := h.controlCall("GET", "/status", nil)
		certs = status["certificates"].([]any)
		settled := 0
		for _, c := range certs {
			if m := c.(map[string]any); m["error"] != "" || m["ready"] == true {
				settled++
			}
		}
		if settled == len(certs) {
			break
		}
	}
	if names := certNames(t, certs); fmt.Sprint(names) != "[*.b.example.com *.example.com]" {
		t.Errorf("managed names: %v", names)
	}
	for _, c := range certs {
		m := c.(map[string]any)
		if stored := m["name"] == "*.example.com"; m["ready"] != stored || (m["error"] == "") != stored {
			t.Errorf("%v: with ACME failing, only the stored certificate is ready", m)
		}
	}
	if calls.Load() == 0 {
		t.Error("the CA was never asked")
	}
	for host, cn := range map[string]string{"a.b.example.com": "Kelso Gateway admin", "x.example.com": "*.example.com", "other.net": "Kelso Gateway admin"} {
		resp, _ := h.get("https://" + host + "/")
		if got := resp.TLS.PeerCertificates[0].Subject.CommonName; got != cn {
			t.Errorf("%s got the certificate for %q, want %q", host, got, cn)
		}
	}
	h.mustPush(h.baseline())
	_, status := h.controlCall("GET", "/status", nil)
	if names := certNames(t, status["certificates"].([]any)); fmt.Sprint(names) != "[*.example.com]" {
		t.Errorf("after the nested hosts went: %v", names)
	}
}

func certNames(t *testing.T, certs []any) []string {
	t.Helper()
	var names []string
	for _, c := range certs {
		names = append(names, c.(map[string]any)["name"].(string))
	}
	return names
}

func TestSettings(t *testing.T) {
	full := map[string]string{
		"GW_LINK_KEY": "k", "GW_ACME_EMAIL": "ops@example.com", "GW_DNS_PROVIDER": "cloudflare",
		"GW_CONTROLLER": "http://main:8000", "GW_ADMIN": "http://main:8001",
	}
	for _, c := range []struct {
		unset, set, value, want string
	}{
		{"GW_ACME_EMAIL", "", "", "kelso-gw cannot start: acme_email is not set\nSet it with `kelso config kelso-gw --edit`."},
		{"GW_DNS_PROVIDER", "", "", "dns_provider is not set\nSet it with"},
		{"", "GW_DNS_PROVIDER", "route53", `dns_provider "route53" is not one kelso-gw knows; it knows: cloudflare` + "\nSet it with"},
		{"GW_LINK_KEY", "", "", "link_key is not set\nSet it with"},
		{"GW_CONTROLLER", "", "", "GW_CONTROLLER must be an http URL"},
	} {
		env := maps.Clone(full)
		delete(env, c.unset)
		if c.set != "" {
			env[c.set] = c.value
		}
		_, err := settingsFrom(func(k string) string { return env[k] })
		if err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("without %s: %v", c.unset+c.set, err)
		}
	}
	s, err := settingsFrom(func(k string) string { return full[k] })
	if err != nil || s.selfSigned {
		t.Errorf("%v %+v", err, s)
	}
	bare := map[string]string{"GW_SELF_SIGNED": "1", "GW_LINK_KEY": "k", "GW_CONTROLLER": "http://main:8000", "GW_ADMIN": "http://main:8001"}
	if s, err = settingsFrom(func(k string) string { return bare[k] }); err != nil || !s.selfSigned {
		t.Errorf("self-signed needs no CA or DNS settings: %v %+v", err, s)
	}
}

func TestLoginSnapshotAndFormLoads(t *testing.T) {
	tot := totals{limit: 3}
	e := entry{Method: "GET", Status: 200, login: true, toApp: true}
	tot.add(&e)
	e.Status = 302
	tot.add(&e)
	e.Status = 401
	tot.add(&e)
	_, _, first := tot.drain("", "i")
	if len(first) != 1 || first[0].Status != 401 {
		t.Fatalf("GET results: %v", first)
	}
	e.Method = "POST"
	e.Status = 200
	for range ringSize {
		tot.add(&e)
	}
	batch, _, second := tot.drain("", "i")
	if len(second) != ringSize || second[0].Status != 200 || first[0].Status != 401 {
		t.Fatal("login snapshot changed or overflowed")
	}
	second[0].Status = 0
	_, _, again := tot.drain("", "i")
	if again[0].Status != 200 {
		t.Fatal("shared login storage")
	}
	_, _, empty := tot.drain(batch, "i")
	if empty == nil || len(empty) != 0 {
		t.Fatal("expected empty list")
	}
}

func TestSeveralDomains(t *testing.T) {
	h := newHarness(t)
	redirected := func(host string) int {
		resp, _, conn, _ := h.exchange("redirect", nil, "GET / HTTP/1.1\r\nHost: "+host+"\r\n\r\n")
		conn.Close()
		return resp.StatusCode
	}
	if code := redirected("jrnl.other.org"); code != 404 {
		t.Errorf("port 80 before any config: %d", code)
	}
	doc := h.baseline(hostDoc{Host: "jrnl.other.org", App: "jrnl", Blocked: true})
	doc.Domains = append(doc.Domains, domainDoc{Name: "other.org", DNSToken: "other-token"})
	h.mustPush(doc)
	// Only the sign-in host's domain can serve apps.
	for host, want := range map[string]int{"jrnl.other.org": 403, "open.example.com": 200} {
		if resp, _ := h.get("https://" + host + "/"); resp.StatusCode != want {
			t.Errorf("%s: %d", host, resp.StatusCode)
		}
		if code := redirected(host); code != 302 {
			t.Errorf("port 80 for %s: %d", host, code)
		}
	}
	if code := redirected("jrnl.elsewhere.net"); code != 404 {
		t.Errorf("port 80 for a name under no domain: %d", code)
	}
	rt := h.f.routing.Load()
	if want := []string{"*.example.com", "*.other.org"}; !slices.Equal(rt.certNames, want) {
		t.Errorf("certificates kept: %v", rt.certNames)
	}

	// Each DNS-01 record is written with its own domain's token, the nearest
	// domain's when one is under another.
	dns := dnsByDomain{tokens: map[string]string{"example.com": "a", "lab.example.com": "b", "other.org": "c"}}
	for name, want := range map[string]string{
		"_acme-challenge": "a", "_acme-challenge.media": "a", "_acme-challenge.lab": "b", "_acme-challenge.x.lab": "b",
	} {
		p, err := dns.provider("example.com.", []libdns.Record{libdns.TXT{Name: name}})
		if err != nil || p.APIToken != want {
			t.Errorf("%s: %v %v", name, p, err)
		}
	}
	if _, err := dns.provider("elsewhere.net.", []libdns.Record{libdns.TXT{Name: "_acme-challenge"}}); err == nil {
		t.Error("a record under no domain got a token")
	}
	if p, err := dns.provider("Example.COM.", []libdns.Record{libdns.TXT{Name: "_acme-challenge.Lab"}}); err != nil || p.APIToken != "b" {
		t.Errorf("a zone named in another case: %v %v", p, err)
	}
	mixed := []libdns.Record{libdns.TXT{Name: "_acme-challenge"}, libdns.TXT{Name: "_acme-challenge.lab"}}
	if _, err := dns.provider("example.com.", mixed); err == nil {
		t.Error("records under two domains were written with one token")
	}
	if _, err := dns.provider("example.com.", nil); err == nil {
		t.Error("no record got a token")
	}
	if changed := dns.set(map[string]string{"example.com": "a", "lab.example.com": "new", "added.net": "d"}); !slices.Equal(changed, []string{"lab.example.com"}) {
		t.Errorf("domains with another token: %v", changed)
	}
}
