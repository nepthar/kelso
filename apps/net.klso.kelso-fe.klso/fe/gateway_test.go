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
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestIPFilter(t *testing.T) {
	dir := t.TempDir()
	dropFile := filepath.Join(dir, "drop.txt")
	authFile := filepath.Join(dir, "auth.txt")
	allowFile := filepath.Join(dir, "allow.txt")

	if err := os.WriteFile(dropFile, []byte("# blocked ranges\n203.0.113.0/24 # test net\n2001:db8:bad::/48\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(authFile, []byte("198.51.100.0/24\n203.0.113.50\n"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(allowFile, []byte("203.0.113.10\n198.51.100.10/32\n"), 0600); err != nil {
		t.Fatal(err)
	}

	f, err := NewIPFilter([]string{
		"drop:" + dropFile,
		"auth:" + authFile,
		"allow:" + allowFile,
		"drop:192.0.2.99",
	})
	if err != nil {
		t.Fatal(err)
	}

	cases := []struct {
		ip   string
		want PolicyAction
	}{
		{"203.0.113.10", ActionAllow},       // allow overrides drop
		{"198.51.100.10", ActionAllow},      // allow overrides auth
		{"203.0.113.50", ActionDrop},        // drop overrides auth
		{"::ffff:203.0.113.42", ActionDrop}, // IPv4-mapped IPv6 unmapped
		{"2001:db8:bad::1", ActionDrop},     // IPv6 drop
		{"192.0.2.99", ActionDrop},          // inline IP drop
		{"198.51.100.42", ActionAuth},       // auth match
		{"10.20.30.40", ActionAllow},        // default allow
	}
	for _, tc := range cases {
		got := f.Check(netip.MustParseAddr(tc.ip))
		if got != tc.want {
			t.Errorf("Check(%s) = %s, want %s", tc.ip, got, tc.want)
		}
	}

	if f.Dropped() != 4 {
		t.Fatalf("Dropped() = %d, want 4", f.Dropped())
	}
	if f.ForcedAuth() != 1 {
		t.Fatalf("ForcedAuth() = %d, want 1", f.ForcedAuth())
	}

	// Malformed spec fails.
	if _, err := NewIPFilter([]string{"bogus:1.2.3.4"}); err == nil {
		t.Fatal("expected error for unknown action")
	}
}

func TestStaticCertProviderReload(t *testing.T) {
	pki := newTestPKI(t)
	dir := t.TempDir()
	cert1, key1, _ := pki.issueServerOnlyCert(t, dir, "one.example.test")

	p, err := NewStaticCertProvider(cert1, key1)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()

	c1, err := p.ClientCertificate()
	if err != nil {
		t.Fatal(err)
	}
	if c1.Leaf == nil || c1.Leaf.DNSNames[0] != "one.example.test" {
		t.Fatalf("unexpected initial cert: %+v", c1.Leaf)
	}

	// Overwrite with a new certificate and bump mtime so reload triggers.
	dir2 := t.TempDir()
	cert2, key2, _ := pki.issueServerOnlyCert(t, dir2, "two.example.test")
	c2Bytes, _ := os.ReadFile(cert2)
	k2Bytes, _ := os.ReadFile(key2)
	if err := os.WriteFile(cert1, c2Bytes, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(key1, k2Bytes, 0600); err != nil {
		t.Fatal(err)
	}
	future := time.Now().Add(2 * time.Second)
	_ = os.Chtimes(cert1, future, future)
	_ = os.Chtimes(key1, future, future)

	c2, err := p.GetCertificate(&tls.ClientHelloInfo{ServerName: "two.example.test"})
	if err != nil {
		t.Fatal(err)
	}
	if c2.Leaf == nil || c2.Leaf.DNSNames[0] != "two.example.test" {
		t.Fatalf("expected reloaded cert two.example.test, got %+v", c2.Leaf)
	}
}

func newRelayClient(t *testing.T, relayTLSAddr string, pki *testPKI) *http.Client {
	t.Helper()
	return &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		Transport: &http.Transport{
			TLSClientConfig: &tls.Config{
				MinVersion: tls.VersionTLS13,
				RootCAs:    pki.rootPool,
			},
			ForceAttemptHTTP2: true,
			DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
				return (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "tcp", relayTLSAddr)
			},
		},
	}
}

func TestGatewayE2EThroughRelay(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, _ := pki.issueServerOnlyCert(t, t.TempDir(), "app.example.test", "*.example.test")
	certProvider, err := NewStaticCertProvider(certPath, keyPath)
	if err != nil {
		t.Fatal(err)
	}
	defer certProvider.Close()

	// Backend HTTP server that echoes headers and supports streaming + HTTP/1.1 WebSocket upgrade.
	var backendCalls atomic.Int64
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		backendCalls.Add(1)
		if r.URL.Path == "/stream" {
			w.Header().Set("Content-Type", "text/event-stream")
			flusher := w.(http.Flusher)
			for i := range 3 {
				fmt.Fprintf(w, "chunk-%d\n", i)
				flusher.Flush()
				time.Sleep(15 * time.Millisecond)
			}
			return
		}
		if r.URL.Path == "/ws" && strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
			hj, ok := w.(http.Hijacker)
			if !ok {
				http.Error(w, "no hijack", http.StatusInternalServerError)
				return
			}
			conn, rw, err := hj.Hijack()
			if err != nil {
				return
			}
			defer conn.Close()
			_, _ = rw.WriteString("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
			_ = rw.Flush()
			line, err := rw.ReadString('\n')
			if err == nil {
				_, _ = rw.WriteString("ws-echo:" + line)
				_ = rw.Flush()
			}
			return
		}
		fmt.Fprintf(w, "real_ip=%s|xff=%s|proto=%s|host=%s|user=%s|cookie=%s",
			r.Header.Get("X-Real-IP"),
			r.Header.Get("X-Forwarded-For"),
			r.Header.Get("X-Forwarded-Proto"),
			r.Header.Get("X-Forwarded-Host"),
			r.Header.Get("X-Auth-User"),
			r.Header.Get("Cookie"),
		)
	}))
	defer backend.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	relay, err := NewRelay(RelayConfig{
		TLSAddr:   "127.0.0.1:0",
		QUICAddr:  "127.0.0.1:0",
		Roots:     pki.rootPool,
		VerifyDNS: false,
		Logger:    testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	var gwLogs syncLogBuffer
	gw, err := NewGateway(GatewayConfig{
		RelayAddr:    relay.QUICAddr(),
		ListenAddr:   "127.0.0.1:0",
		CertProvider: certProvider,
		RelayPin:     "sha256:" + relay.Pin(),
		Routes: []RouteConfig{
			{
				Host:         "app.example.test",
				Upstream:     backend.URL,
				Auth:         false,
				StripHeaders: []string{"X-Auth-User"},
			},
		},
		StatsInterval: 50 * time.Millisecond,
		Logger:        log.New(&gwLogs, "", 0),
	})
	if err != nil {
		t.Fatal(err)
	}
	go gw.Run(ctx)

	waitForRoute(t, relay, "app.example.test")

	// 1. Normal HTTPS request through A -> relay (B) -> gateway (C) -> backend.
	// Spoofed X-Real-IP, X-Forwarded-For, and X-Auth-User must be stripped/overwritten.
	client := newRelayClient(t, relay.TLSAddr(), pki)
	req, _ := http.NewRequest("GET", "https://app.example.test/hello", nil)
	req.Header.Set("X-Real-IP", "1.2.3.4")
	req.Header.Set("X-Forwarded-For", "5.6.7.8")
	req.Header.Set("X-Auth-User", "spoofed-admin")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("GET via relay->gateway: %v", err)
	}
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status = %d, want 200", resp.StatusCode)
	}
	want := "real_ip=127.0.0.1|xff=127.0.0.1|proto=https|host=app.example.test|user=|cookie="
	if string(body) != want {
		t.Fatalf("got %q, want %q", string(body), want)
	}

	// 2. Streaming response via FlushInterval: -1.
	streamResp, err := client.Get("https://app.example.test/stream")
	if err != nil {
		t.Fatalf("stream GET: %v", err)
	}
	streamBody, _ := io.ReadAll(streamResp.Body)
	_ = streamResp.Body.Close()
	if string(streamBody) != "chunk-0\nchunk-1\nchunk-2\n" {
		t.Fatalf("stream body = %q", string(streamBody))
	}

	// 3. WebSocket (HTTP/1.1 Upgrade) through A -> relay -> gateway -> backend.
	rawConn, err := net.DialTimeout("tcp", relay.TLSAddr(), 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer rawConn.Close()
	tlsConn := tls.Client(rawConn, &tls.Config{
		MinVersion: tls.VersionTLS13,
		ServerName: "app.example.test",
		RootCAs:    pki.rootPool,
		NextProtos: []string{"http/1.1"},
	})
	if err := tlsConn.Handshake(); err != nil {
		t.Fatalf("ws tls handshake: %v", err)
	}
	_, _ = io.WriteString(tlsConn, "GET /ws HTTP/1.1\r\nHost: app.example.test\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n")
	br := bufio.NewReader(tlsConn)
	statusLine, err := br.ReadString('\n')
	if err != nil || !strings.Contains(statusLine, "101") {
		t.Fatalf("expected 101 Switching Protocols, got %q (err=%v)", statusLine, err)
	}
	for {
		hdrLine, err := br.ReadString('\n')
		if err != nil {
			t.Fatalf("reading upgrade headers: %v", err)
		}
		if hdrLine == "\r\n" {
			break
		}
	}
	_, _ = io.WriteString(tlsConn, "ping-ws\n")
	wsReply, err := br.ReadString('\n')
	if err != nil || wsReply != "ws-echo:ping-ws\n" {
		t.Fatalf("ws reply = %q (err=%v), want %q", wsReply, err, "ws-echo:ping-ws\n")
	}

	// 4. Direct -listen endpoint also works with real IP.
	directClient := newRelayClient(t, gw.ListenAddr(), pki)
	dResp, err := directClient.Get("https://app.example.test/direct")
	if err != nil {
		t.Fatalf("direct HTTPS GET: %v", err)
	}
	dBody, _ := io.ReadAll(dResp.Body)
	_ = dResp.Body.Close()
	if string(dBody) != want {
		t.Fatalf("direct got %q, want %q", string(dBody), want)
	}

	// 5. Verify gateway periodic stats log fires.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && !strings.Contains(gwLogs.String(), "stats: active=") {
		time.Sleep(15 * time.Millisecond)
	}
	if !strings.Contains(gwLogs.String(), "stats: active=") {
		t.Fatalf("expected gateway stats log, got:\n%s", gwLogs.String())
	}
}

func TestGatewayIPFilterDropPreTLS(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, _ := pki.issueServerOnlyCert(t, t.TempDir(), "drop.example.test")
	certProvider, err := NewStaticCertProvider(certPath, keyPath)
	if err != nil {
		t.Fatal(err)
	}
	defer certProvider.Close()

	var backendCalls, authCalls atomic.Int64
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		backendCalls.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer backend.Close()
	authSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		authCalls.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer authSrv.Close()

	ipFilter, err := NewIPFilter([]string{"drop:127.0.0.1/32"})
	if err != nil {
		t.Fatal(err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	relay, err := NewRelay(RelayConfig{
		TLSAddr:   "127.0.0.1:0",
		QUICAddr:  "127.0.0.1:0",
		Roots:     pki.rootPool,
		VerifyDNS: false,
		Logger:    testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	gw, err := NewGateway(GatewayConfig{
		RelayAddr:    relay.QUICAddr(),
		CertProvider: certProvider,
		RelayPin:     relay.Pin(),
		Routes: []RouteConfig{
			{Host: "drop.example.test", Upstream: backend.URL, Auth: true},
		},
		ForwardAuth: authSrv.URL,
		IPFilter:    ipFilter,
		Logger:      testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go gw.Run(ctx)

	waitForRoute(t, relay, "drop.example.test")

	// Client A connects to relay -> gateway hard-drops pre-TLS -> handshake fails!
	rawConn, err := net.DialTimeout("tcp", relay.TLSAddr(), 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer rawConn.Close()
	tc := tls.Client(rawConn, &tls.Config{
		MinVersion: tls.VersionTLS13,
		ServerName: "drop.example.test",
		RootCAs:    pki.rootPool,
	})
	if err := tc.Handshake(); err == nil {
		t.Fatal("expected pre-TLS drop to fail TLS handshake")
	}
	if backendCalls.Load() != 0 {
		t.Fatalf("backend saw %d calls, want 0", backendCalls.Load())
	}
	if authCalls.Load() != 0 {
		t.Fatalf("forwardAuth saw %d calls, want 0", authCalls.Load())
	}
	if ipFilter.Dropped() != 1 {
		t.Fatalf("ipFilter.Dropped() = %d, want 1", ipFilter.Dropped())
	}
}

func TestGatewayIPFilterForcedAuthAndAllowOverride(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, _ := pki.issueServerOnlyCert(t, t.TempDir(), "auth.example.test")
	certProvider, err := NewStaticCertProvider(certPath, keyPath)
	if err != nil {
		t.Fatal(err)
	}
	defer certProvider.Close()

	var backendCalls, authCalls atomic.Int64
	backend := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		backendCalls.Add(1)
		fmt.Fprintf(w, "user=%s|cookie=%s|ip=%s",
			r.Header.Get("X-Auth-User"),
			r.Header.Get("Cookie"),
			r.Header.Get("X-Real-IP"),
		)
	}))
	defer backend.Close()

	authSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		authCalls.Add(1)
		if r.Header.Get("X-Real-IP") != "127.0.0.1" || r.Header.Get("X-Forwarded-Proto") != "https" {
			http.Error(w, "missing forwarded headers", http.StatusBadRequest)
			return
		}
		if r.Header.Get("Cookie") != "session=valid" {
			w.Header().Set("Location", "https://login.example.test/?rd="+r.Header.Get("X-Forwarded-Uri"))
			w.WriteHeader(http.StatusFound)
			_, _ = w.Write([]byte("login required"))
			return
		}
		w.Header().Set("X-Auth-User", "alice")
		w.Header().Set("Cookie", "session=valid")
		w.WriteHeader(http.StatusOK)
	}))
	defer authSrv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	relay, err := NewRelay(RelayConfig{
		TLSAddr:   "127.0.0.1:0",
		QUICAddr:  "127.0.0.1:0",
		Roots:     pki.rootPool,
		VerifyDNS: false,
		Logger:    testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	// Subtest 1: ActionAuth forces forwardAuth on an Auth: false route.
	t.Run("forced-auth", func(t *testing.T) {
		gwCtx, gwCancel := context.WithCancel(ctx)
		defer gwCancel()

		ipFilter, err := NewIPFilter([]string{"auth:127.0.0.1/32"})
		if err != nil {
			t.Fatal(err)
		}
		gw, err := NewGateway(GatewayConfig{
			RelayAddr:    relay.QUICAddr(),
			CertProvider: certProvider,
			RelayPin:     relay.Pin(),
			Routes: []RouteConfig{
				{
					Host:         "auth.example.test",
					Upstream:     backend.URL,
					Auth:         false, // Auth is false on route, forced by IPFilter!
					StripHeaders: []string{"X-Auth-User"},
				},
			},
			ForwardAuth: authSrv.URL,
			IPFilter:    ipFilter,
			Logger:      testLog(t),
		})
		if err != nil {
			t.Fatal(err)
		}
		go gw.Run(gwCtx)
		waitForRoute(t, relay, "auth.example.test")

		client := newRelayClient(t, relay.TLSAddr(), pki)

		// Without cookie -> blocked by forwardAuth (302), backend sees 0 calls.
		req1, _ := http.NewRequest("GET", "https://auth.example.test/secret", nil)
		req1.Header.Set("X-Auth-User", "spoofed")
		resp1, err := client.Do(req1)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp1.Body.Close()
		if resp1.StatusCode != http.StatusFound {
			t.Fatalf("unauthenticated status = %d, want 302", resp1.StatusCode)
		}
		if backendCalls.Load() != 0 {
			t.Fatalf("backend saw %d calls before auth, want 0", backendCalls.Load())
		}

		// With valid cookie -> allowed (200), identity header forwarded from forwardAuth.
		req2, _ := http.NewRequest("GET", "https://auth.example.test/secret", nil)
		req2.Header.Set("Cookie", "session=valid")
		req2.Header.Set("X-Auth-User", "spoofed")
		resp2, err := client.Do(req2)
		if err != nil {
			t.Fatal(err)
		}
		body2, _ := io.ReadAll(resp2.Body)
		_ = resp2.Body.Close()
		if resp2.StatusCode != http.StatusOK {
			t.Fatalf("authenticated status = %d, want 200", resp2.StatusCode)
		}
		if string(body2) != "user=alice|cookie=session=valid|ip=127.0.0.1" {
			t.Fatalf("got %q, want user=alice|cookie=session=valid|ip=127.0.0.1", string(body2))
		}
		if ipFilter.ForcedAuth() < 1 {
			t.Fatalf("expected ipFilter.ForcedAuth() >= 1, got %d", ipFilter.ForcedAuth())
		}
	})

	// Subtest 2: ActionAuth without -forward-auth returns 403 Forbidden.
	t.Run("forced-auth-no-forward-auth-403", func(t *testing.T) {
		gwCtx, gwCancel := context.WithCancel(ctx)
		defer gwCancel()

		ipFilter, err := NewIPFilter([]string{"auth:127.0.0.1/32"})
		if err != nil {
			t.Fatal(err)
		}
		gw, err := NewGateway(GatewayConfig{
			ListenAddr:   "127.0.0.1:0",
			CertProvider: certProvider,
			Routes: []RouteConfig{
				{Host: "auth.example.test", Upstream: backend.URL, Auth: false},
			},
			IPFilter: ipFilter,
			Logger:   testLog(t),
		})
		if err != nil {
			t.Fatal(err)
		}
		go gw.Run(gwCtx)

		client := newRelayClient(t, gw.ListenAddr(), pki)
		resp, err := client.Get("https://auth.example.test/nope")
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusForbidden {
			t.Fatalf("status = %d, want 403", resp.StatusCode)
		}
	})

	// Subtest 3: ActionAllow overrides ActionDrop and ActionAuth through relay E2E.
	t.Run("allow-overrides-drop-and-auth", func(t *testing.T) {
		gwCtx, gwCancel := context.WithCancel(ctx)
		defer gwCancel()

		// Wait briefly for previous gateway's tunnel to unregister from relay.
		deadline := time.Now().Add(2 * time.Second)
		for time.Now().Before(deadline) && relay.HasRoute("auth.example.test") {
			time.Sleep(10 * time.Millisecond)
		}

		authBefore := authCalls.Load()
		ipFilter, err := NewIPFilter([]string{
			"drop:127.0.0.0/8",
			"auth:127.0.0.0/8",
			"allow:127.0.0.1/32",
		})
		if err != nil {
			t.Fatal(err)
		}
		gw, err := NewGateway(GatewayConfig{
			RelayAddr:    relay.QUICAddr(),
			CertProvider: certProvider,
			RelayPin:     relay.Pin(),
			Routes: []RouteConfig{
				{Host: "auth.example.test", Upstream: backend.URL, Auth: false},
			},
			ForwardAuth: authSrv.URL,
			IPFilter:    ipFilter,
			Logger:      testLog(t),
		})
		if err != nil {
			t.Fatal(err)
		}
		go gw.Run(gwCtx)
		waitForRoute(t, relay, "auth.example.test")

		client := newRelayClient(t, relay.TLSAddr(), pki)
		resp, err := client.Get("https://auth.example.test/open")
		if err != nil {
			t.Fatal(err)
		}
		body, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("status = %d, want 200", resp.StatusCode)
		}
		if string(body) != "user=|cookie=|ip=127.0.0.1" {
			t.Fatalf("got %q", string(body))
		}
		if authCalls.Load() != authBefore {
			t.Fatalf("allow override must bypass forwardAuth, saw %d calls", authCalls.Load()-authBefore)
		}
	})
}

func TestGatewayConfigFileLoading(t *testing.T) {
	dir := t.TempDir()

	arrPath := filepath.Join(dir, "routes-array.json")
	if err := os.WriteFile(arrPath, []byte(`[{"host":"a.example.com","upstream":"http://127.0.0.1:8080","auth":true,"strip_headers":["Remote-User"]}]`), 0600); err != nil {
		t.Fatal(err)
	}
	arrCfg, err := loadGatewayConfigFile(arrPath)
	if err != nil {
		t.Fatal(err)
	}
	if len(arrCfg.Routes) != 1 || arrCfg.Routes[0].Host != "a.example.com" || !arrCfg.Routes[0].Auth {
		t.Fatalf("unexpected array config: %+v", arrCfg)
	}

	objPath := filepath.Join(dir, "gateway-obj.json")
	if err := os.WriteFile(objPath, []byte(`{"forward_auth":"http://127.0.0.1:9091/auth","ip_filter":["drop:203.0.113.0/24"],"routes":[{"host":"b.example.com","upstream":"http://127.0.0.1:8081"}]}`), 0600); err != nil {
		t.Fatal(err)
	}
	objCfg, err := loadGatewayConfigFile(objPath)
	if err != nil {
		t.Fatal(err)
	}
	if objCfg.ForwardAuth != "http://127.0.0.1:9091/auth" || len(objCfg.Routes) != 1 || len(objCfg.IPFilter) != 1 {
		t.Fatalf("unexpected object config: %+v", objCfg)
	}
}

func newUnixHTTPClient(sock string) *http.Client {
	return &http.Client{
		Timeout: 5 * time.Second,
		Transport: &http.Transport{
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, "unix", sock)
			},
		},
	}
}

func putControl(t *testing.T, client *http.Client, path, contentType, body string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(http.MethodPut, "http://unix"+path, strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("PUT %s: %v", path, err)
	}
	return resp
}

func TestGatewayControlSocketHotReload(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, _ := pki.issueServerOnlyCert(t, t.TempDir(), "dyn.example.test", "second.example.test")

	backend1 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = fmt.Fprintf(w, "b1|user=%s|ip=%s", r.Header.Get("Remote-User"), r.Header.Get("X-Real-IP"))
	}))
	defer backend1.Close()

	backend2 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = fmt.Fprint(w, "b2-ok")
	}))
	defer backend2.Close()

	authSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Cookie") == "session=ok" {
			w.Header().Set("Remote-User", "carol")
			w.WriteHeader(http.StatusOK)
			return
		}
		http.Error(w, "sign-in required", http.StatusUnauthorized)
	}))
	defer authSrv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	// Start a relay (initially NOT connected to gateway) so we can hot-enable via conf_relay.
	relay, err := NewRelay(RelayConfig{
		TLSAddr:   "127.0.0.1:0",
		QUICAddr:  "127.0.0.1:0",
		Roots:     pki.rootPool,
		VerifyDNS: false,
		Logger:    testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	cp, err := NewStaticCertProvider(certPath, keyPath)
	if err != nil {
		t.Fatal(err)
	}
	defer cp.Close()

	// Use short /tmp socket path so macOS 104-byte Unix socket path limit is never hit.
	sockDir, err := os.MkdirTemp("", "bouncer-ctl-")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(sockDir)
	sockPath := filepath.Join(sockDir, "ctl.sock")

	gw, err := NewGateway(GatewayConfig{
		ListenAddr:    "127.0.0.1:0",
		ControlSocket: sockPath,
		CertProvider:  cp,
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go gw.Run(ctx)

	ctl := newUnixHTTPClient(sockPath)
	direct := newRelayClient(t, gw.ListenAddr(), pki)

	// 1. Initially 0 routes -> 404.
	resp, err := direct.Get("https://dyn.example.test/")
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("initial status = %d, want 404", resp.StatusCode)
	}

	// 2. PUT /v1/conf_routes -> immediately activates both routes and forward_auth.
	routesBody := fmt.Sprintf(`{
		"forward_auth": %q,
		"routes": [
			{"host":"dyn.example.test","upstream":%q,"auth":false,"strip_headers":["Remote-User"]},
			{"host":"second.example.test","upstream":%q}
		]
	}`, authSrv.URL, backend1.URL, backend2.URL)
	r := putControl(t, ctl, "/v1/conf_routes", "application/json", routesBody)
	_ = r.Body.Close()
	if r.StatusCode != http.StatusOK {
		t.Fatalf("PUT conf_routes status = %d, want 200", r.StatusCode)
	}

	resp, err = direct.Get("https://dyn.example.test/")
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || string(body) != "b1|user=|ip=127.0.0.1" {
		t.Fatalf("after conf_routes: status=%d body=%q", resp.StatusCode, string(body))
	}

	// 3. Invalid PUT /v1/conf_routes returns 400 and preserves previous active routes.
	badR := putControl(t, ctl, "/v1/conf_routes", "application/json", `{"routes":[{"host":"bad host","upstream":"not-a-url"}]}`)
	_ = badR.Body.Close()
	if badR.StatusCode != http.StatusBadRequest {
		t.Fatalf("invalid conf_routes status = %d, want 400", badR.StatusCode)
	}
	resp, err = direct.Get("https://second.example.test/")
	if err != nil {
		t.Fatal(err)
	}
	body, _ = io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || string(body) != "b2-ok" {
		t.Fatalf("old route must survive bad reload: status=%d body=%q", resp.StatusCode, string(body))
	}

	// 4. PUT /v1/conf_authlist (text/plain with # and ; Spamhaus comments) forces auth immediately!
	r = putControl(t, ctl, "/v1/conf_authlist", "text/plain", "# datacenter\n127.0.0.0/8 ; SBL12345\n")
	_ = r.Body.Close()
	if r.StatusCode != http.StatusOK {
		t.Fatalf("PUT conf_authlist status = %d, want 200", r.StatusCode)
	}
	resp, err = direct.Get("https://dyn.example.test/")
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected forced auth 401, got %d", resp.StatusCode)
	}
	reqAuthed, _ := http.NewRequest(http.MethodGet, "https://dyn.example.test/", nil)
	reqAuthed.Header.Set("Cookie", "session=ok")
	resp, err = direct.Do(reqAuthed)
	if err != nil {
		t.Fatal(err)
	}
	body, _ = io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || string(body) != "b1|user=carol|ip=127.0.0.1" {
		t.Fatalf("authed request: status=%d body=%q", resp.StatusCode, string(body))
	}

	// 5. PUT /v1/conf_droplist -> hard drops new connections pre-TLS.
	r = putControl(t, ctl, "/v1/conf_droplist", "text/plain", "127.0.0.1/32 ; blocked\n")
	_ = r.Body.Close()
	if r.StatusCode != http.StatusOK {
		t.Fatalf("PUT conf_droplist status = %d, want 200", r.StatusCode)
	}
	// Bad droplist reload must fail 400 and keep the active drop intact.
	badDrop := putControl(t, ctl, "/v1/conf_droplist", "text/plain", "not-a-cidr\n")
	_ = badDrop.Body.Close()
	if badDrop.StatusCode != http.StatusBadRequest {
		t.Fatalf("invalid conf_droplist status = %d, want 400", badDrop.StatusCode)
	}
	freshClient := newRelayClient(t, gw.ListenAddr(), pki)
	if _, err := freshClient.Get("https://dyn.example.test/"); err == nil {
		t.Fatal("expected dropped client to fail pre-TLS")
	}

	// 6. PUT /v1/conf_allowlist (JSON) overrides both droplist and authlist without touching them.
	r = putControl(t, ctl, "/v1/conf_allowlist", "application/json", `{"cidrs":["127.0.0.1"]}`)
	_ = r.Body.Close()
	if r.StatusCode != http.StatusOK {
		t.Fatalf("PUT conf_allowlist status = %d, want 200", r.StatusCode)
	}
	freshClient2 := newRelayClient(t, gw.ListenAddr(), pki)
	resp, err = freshClient2.Get("https://dyn.example.test/")
	if err != nil {
		t.Fatalf("allowlisted client failed: %v", err)
	}
	body, _ = io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || string(body) != "b1|user=|ip=127.0.0.1" {
		t.Fatalf("allowlisted client: status=%d body=%q", resp.StatusCode, string(body))
	}

	// 7. PUT /v1/conf_relay -> hot-connects gateway to relay and serves traffic through B!
	relayBody := fmt.Sprintf(`{"relay":%q,"pin":%q}`, relay.QUICAddr(), "sha256:"+relay.Pin())
	r = putControl(t, ctl, "/v1/conf_relay", "application/json", relayBody)
	_ = r.Body.Close()
	if r.StatusCode != http.StatusOK {
		t.Fatalf("PUT conf_relay status = %d, want 200", r.StatusCode)
	}
	waitForRoute(t, relay, "dyn.example.test")

	viaRelay := newRelayClient(t, relay.TLSAddr(), pki)
	resp, err = viaRelay.Get("https://dyn.example.test/")
	if err != nil {
		t.Fatalf("request via hot-enabled relay failed: %v", err)
	}
	body, _ = io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || string(body) != "b1|user=|ip=127.0.0.1" {
		t.Fatalf("via relay: status=%d body=%q", resp.StatusCode, string(body))
	}

	// 8. GET /v1/stats reports live routes, ip_lists, and relay state.
	statsResp, err := ctl.Get("http://unix/v1/stats")
	if err != nil {
		t.Fatal(err)
	}
	var snap gatewayStatsSnapshot
	if err := json.NewDecoder(statsResp.Body).Decode(&snap); err != nil {
		t.Fatal(err)
	}
	_ = statsResp.Body.Close()
	if snap.Routes != 2 || snap.IPLists.Allow != 1 || snap.IPLists.Drop != 1 || snap.IPLists.Auth != 1 || !snap.Relay.Connected {
		t.Fatalf("unexpected stats snapshot: %+v", snap)
	}

	// 9. Disabling relay via {"relay":""} disconnects cleanly from B.
	r = putControl(t, ctl, "/v1/conf_relay", "application/json", `{"relay":""}`)
	_ = r.Body.Close()
	if r.StatusCode != http.StatusOK {
		t.Fatalf("disable conf_relay status = %d, want 200", r.StatusCode)
	}
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) && relay.HasRoute("dyn.example.test") {
		time.Sleep(15 * time.Millisecond)
	}
	if relay.HasRoute("dyn.example.test") {
		t.Fatal("expected relay route to clear after disabling relay")
	}
}
