package main

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/binary"
	"encoding/pem"
	"fmt"
	"io"
	"log"
	"math/big"
	"net"
	"net/http"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"testing/iotest"
	"time"
)

type testPKI struct {
	rootCert *x509.Certificate
	rootKey  *ecdsa.PrivateKey
	rootPool *x509.CertPool
	interDER []byte
	interCrt *x509.Certificate
	interKey *ecdsa.PrivateKey
}

func newTestPKI(t *testing.T) *testPKI {
	t.Helper()
	now := time.Now()

	rootKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	rootTmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "Test Root CA"},
		NotBefore:             now.Add(-time.Hour),
		NotAfter:              now.Add(24 * time.Hour),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
	}
	rootDER, err := x509.CreateCertificate(rand.Reader, rootTmpl, rootTmpl, &rootKey.PublicKey, rootKey)
	if err != nil {
		t.Fatal(err)
	}
	rootCert, err := x509.ParseCertificate(rootDER)
	if err != nil {
		t.Fatal(err)
	}
	pool := x509.NewCertPool()
	pool.AddCert(rootCert)

	interKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	interTmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(2),
		Subject:               pkix.Name{CommonName: "Test Intermediate CA"},
		NotBefore:             now.Add(-time.Hour),
		NotAfter:              now.Add(24 * time.Hour),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
	}
	interDER, err := x509.CreateCertificate(rand.Reader, interTmpl, rootCert, &interKey.PublicKey, rootKey)
	if err != nil {
		t.Fatal(err)
	}
	interCert, err := x509.ParseCertificate(interDER)
	if err != nil {
		t.Fatal(err)
	}

	return &testPKI{
		rootCert: rootCert,
		rootKey:  rootKey,
		rootPool: pool,
		interDER: interDER,
		interCrt: interCert,
		interKey: interKey,
	}
}

// issueServerOnlyCert creates a cert chain with ONLY ExtKeyUsageServerAuth (no
// ExtKeyUsageClientAuth) to match public CAs dropping clientAuth EKU.
func (p *testPKI) issueServerOnlyCert(t *testing.T, dir string, dnsNames ...string) (certPath, keyPath string, tlsCert tls.Certificate) {
	t.Helper()
	leafKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	serial, _ := rand.Int(rand.Reader, big.NewInt(1<<62))
	now := time.Now()
	leafTmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject:      pkix.Name{CommonName: dnsNames[0]},
		DNSNames:     dnsNames,
		NotBefore:    now.Add(-time.Hour),
		NotAfter:     now.Add(24 * time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	leafDER, err := x509.CreateCertificate(rand.Reader, leafTmpl, p.interCrt, &leafKey.PublicKey, p.interKey)
	if err != nil {
		t.Fatal(err)
	}

	certPath = filepath.Join(dir, "fullchain.pem")
	keyPath = filepath.Join(dir, "privkey.pem")

	var certPEM bytes.Buffer
	_ = pem.Encode(&certPEM, &pem.Block{Type: "CERTIFICATE", Bytes: leafDER})
	_ = pem.Encode(&certPEM, &pem.Block{Type: "CERTIFICATE", Bytes: p.interDER})
	if err := os.WriteFile(certPath, certPEM.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}

	keyDER, err := x509.MarshalECPrivateKey(leafKey)
	if err != nil {
		t.Fatal(err)
	}
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER})
	if err := os.WriteFile(keyPath, keyPEM, 0600); err != nil {
		t.Fatal(err)
	}

	tlsCert, err = tls.LoadX509KeyPair(certPath, keyPath)
	if err != nil {
		t.Fatal(err)
	}
	return certPath, keyPath, tlsCert
}

func captureRealClientHello(t *testing.T, serverName string) []byte {
	t.Helper()
	c1, c2 := net.Pipe()
	defer c1.Close()
	defer c2.Close()

	go func() {
		tc := tls.Client(c1, &tls.Config{ServerName: serverName})
		_ = tc.Handshake()
	}()

	var hdr [5]byte
	if _, err := io.ReadFull(c2, hdr[:]); err != nil {
		t.Fatal(err)
	}
	recLen := int(binary.BigEndian.Uint16(hdr[3:5]))
	body := make([]byte, recLen)
	if _, err := io.ReadFull(c2, body); err != nil {
		t.Fatal(err)
	}
	return append(hdr[:], body...)
}

func TestPeekClientHello(t *testing.T) {
	hello := captureRealClientHello(t, "App.Example.COM")

	// Normal read + exact wire preservation
	sni, raw, err := peekClientHello(bytes.NewReader(hello), maxTLSRecordLen)
	if err != nil {
		t.Fatalf("peekClientHello: %v", err)
	}
	if sni != "app.example.com" {
		t.Fatalf("got sni %q, want app.example.com", sni)
	}
	if !bytes.Equal(raw, hello) {
		t.Fatal("raw ClientHello bytes were altered")
	}

	// One-byte trickle read (simulates fragmented TCP segments / large PQ ClientHello)
	sni, raw, err = peekClientHello(iotest.OneByteReader(bytes.NewReader(hello)), maxTLSRecordLen)
	if err != nil {
		t.Fatalf("fragmented peekClientHello: %v", err)
	}
	if sni != "app.example.com" || !bytes.Equal(raw, hello) {
		t.Fatalf("fragmented mismatch: sni=%q len=%d", sni, len(raw))
	}

	// Split ClientHello across two TLS records
	payload := hello[5:]
	half := len(payload) / 2
	var split bytes.Buffer
	split.Write([]byte{0x16, 0x03, 0x01, byte(half >> 8), byte(half)})
	split.Write(payload[:half])
	rem := len(payload) - half
	split.Write([]byte{0x16, 0x03, 0x01, byte(rem >> 8), byte(rem)})
	split.Write(payload[half:])
	sni, raw, err = peekClientHello(bytes.NewReader(split.Bytes()), maxTLSRecordLen)
	if err != nil {
		t.Fatalf("split-record peekClientHello: %v", err)
	}
	if sni != "app.example.com" || !bytes.Equal(raw, split.Bytes()) {
		t.Fatalf("split-record mismatch: sni=%q", sni)
	}

	// Non-TLS input must fail
	if _, _, err := peekClientHello(strings.NewReader("GET / HTTP/1.1\r\n\r\n"), maxTLSRecordLen); err == nil {
		t.Fatal("expected error for plain HTTP input")
	}
}

func TestProxyV2RoundTrip(t *testing.T) {
	cases := []struct {
		name     string
		src, dst netip.AddrPort
		wantSrc  netip.AddrPort
		wantDst  netip.AddrPort
		wantLen  int
	}{
		{
			name:    "ipv4",
			src:     netip.MustParseAddrPort("203.0.113.42:54321"),
			dst:     netip.MustParseAddrPort("198.51.100.7:443"),
			wantSrc: netip.MustParseAddrPort("203.0.113.42:54321"),
			wantDst: netip.MustParseAddrPort("198.51.100.7:443"),
			wantLen: 28,
		},
		{
			name:    "ipv4-mapped-ipv6-unmapped",
			src:     netip.MustParseAddrPort("[::ffff:203.0.113.42]:54321"),
			dst:     netip.MustParseAddrPort("[::ffff:198.51.100.7]:443"),
			wantSrc: netip.MustParseAddrPort("203.0.113.42:54321"),
			wantDst: netip.MustParseAddrPort("198.51.100.7:443"),
			wantLen: 28,
		},
		{
			name:    "ipv6",
			src:     netip.MustParseAddrPort("[2001:db8::1]:12345"),
			dst:     netip.MustParseAddrPort("[2001:db8::2]:443"),
			wantSrc: netip.MustParseAddrPort("[2001:db8::1]:12345"),
			wantDst: netip.MustParseAddrPort("[2001:db8::2]:443"),
			wantLen: 52,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			enc, err := encodeProxyV2(tc.src, tc.dst)
			if err != nil {
				t.Fatal(err)
			}
			if len(enc) != tc.wantLen {
				t.Fatalf("len=%d, want %d", len(enc), tc.wantLen)
			}
			gotSrc, gotDst, raw, err := readProxyV2(bytes.NewReader(enc))
			if err != nil {
				t.Fatal(err)
			}
			if gotSrc != tc.wantSrc || gotDst != tc.wantDst {
				t.Fatalf("got (%s, %s), want (%s, %s)", gotSrc, gotDst, tc.wantSrc, tc.wantDst)
			}
			if !bytes.Equal(raw, enc) {
				t.Fatal("raw header mismatch")
			}
		})
	}

	if _, _, _, err := readProxyV2(strings.NewReader("not-a-proxy-header-at-all")); err == nil {
		t.Fatal("expected error on invalid signature")
	}
}

func startTLSBackend(t *testing.T, cert tls.Certificate, expectProxyV2 bool) (addr string, closeFn func()) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	tlsConf := &tls.Config{
		MinVersion:   tls.VersionTLS13,
		Certificates: []tls.Certificate{cert},
	}

	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				peer := conn.RemoteAddr().String()
				if expectProxyV2 {
					src, _, _, err := readProxyV2(conn)
					if err != nil {
						return
					}
					peer = src.String()
				}
				tc := tls.Server(conn, tlsConf)
				if err := tc.Handshake(); err != nil {
					return
				}
				defer tc.Close()
				msg, err := io.ReadAll(tc)
				if err != nil {
					return
				}
				_, _ = fmt.Fprintf(tc, "from-C|peer=%s|echo=%s", peer, string(msg))
			}(c)
		}
	}()

	return ln.Addr().String(), func() {
		_ = ln.Close()
		wg.Wait()
	}
}

func waitForRoute(t *testing.T, r *Relay, host string) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if r.HasRoute(host) {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for route %q", host)
}

func roundTripClient(t *testing.T, relayTLSAddr, serverName string, roots *x509.CertPool, msg string) (reply string, clientLocalAddr string) {
	t.Helper()
	rawConn, err := net.DialTimeout("tcp", relayTLSAddr, 5*time.Second)
	if err != nil {
		t.Fatalf("dial relay: %v", err)
	}
	defer rawConn.Close()
	clientLocalAddr = rawConn.LocalAddr().String()

	tc := tls.Client(rawConn, &tls.Config{
		MinVersion: tls.VersionTLS13,
		ServerName: serverName,
		RootCAs:    roots,
	})
	if err := tc.Handshake(); err != nil {
		t.Fatalf("E2E TLS handshake failed: %v", err)
	}
	if _, err := tc.Write([]byte(msg)); err != nil {
		t.Fatalf("write: %v", err)
	}
	_ = tc.CloseWrite()
	body, err := io.ReadAll(tc)
	if err != nil {
		t.Fatalf("read: %v", err)
	}
	return string(body), clientLocalAddr
}

func testLog(t *testing.T) *log.Logger {
	t.Helper()
	return log.New(testLogWriter{t}, "", 0)
}

type testLogWriter struct{ t *testing.T }

func (w testLogWriter) Write(p []byte) (int, error) {
	w.t.Log(strings.TrimRight(string(p), "\n"))
	return len(p), nil
}

func TestEndToEndServerAuthOnlyCert(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, leafTLS := pki.issueServerOnlyCert(t, t.TempDir(), "x.domain.com")

	backendAddr, stopBackend := startTLSBackend(t, leafTLS, true)
	defer stopBackend()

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

	agent, err := NewAgent(AgentConfig{
		RelayAddr:     relay.QUICAddr(),
		CertPath:      certPath,
		KeyPath:       keyPath,
		BackendAddr:   backendAddr,
		ProxyProtocol: true,
		RelayPin:      "sha256:" + relay.Pin(),
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go agent.Run(ctx)

	waitForRoute(t, relay, "x.domain.com")

	// Send several concurrent E2E TLS connections from A through B to C
	var wg sync.WaitGroup
	for i := range 5 {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			msg := fmt.Sprintf("ping-%d", id)
			reply, localAddr := roundTripClient(t, relay.TLSAddr(), "x.domain.com", pki.rootPool, msg)
			want := fmt.Sprintf("from-C|peer=%s|echo=%s", localAddr, msg)
			if reply != want {
				t.Errorf("got %q, want %q", reply, want)
			}
		}(i)
	}
	wg.Wait()

	// Unknown SNI should fail handshake cleanly
	rawConn, err := net.DialTimeout("tcp", relay.TLSAddr(), 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer rawConn.Close()
	badTLS := tls.Client(rawConn, &tls.Config{ServerName: "unclaimed.domain.com", RootCAs: pki.rootPool})
	if err := badTLS.Handshake(); err == nil {
		t.Fatal("expected handshake failure for unclaimed SNI")
	}
}

func TestStripProxyProtocol(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, leafTLS := pki.issueServerOnlyCert(t, t.TempDir(), "plain.domain.com")

	// Backend does NOT expect PROXY protocol v2
	backendAddr, stopBackend := startTLSBackend(t, leafTLS, false)
	defer stopBackend()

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

	agent, err := NewAgent(AgentConfig{
		RelayAddr:     relay.QUICAddr(),
		CertPath:      certPath,
		KeyPath:       keyPath,
		BackendAddr:   backendAddr,
		ProxyProtocol: false,
		RelayPin:      relay.Pin(),
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go agent.Run(ctx)

	waitForRoute(t, relay, "plain.domain.com")

	reply, _ := roundTripClient(t, relay.TLSAddr(), "plain.domain.com", pki.rootPool, "hi")
	if !strings.HasSuffix(reply, "|echo=hi") {
		t.Fatalf("unexpected reply %q", reply)
	}
}

func TestWildcardCertRouting(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, leafTLS := pki.issueServerOnlyCert(t, t.TempDir(), "*.example.test")

	backendAddr, stopBackend := startTLSBackend(t, leafTLS, true)
	defer stopBackend()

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

	agent, err := NewAgent(AgentConfig{
		RelayAddr:     relay.QUICAddr(),
		CertPath:      certPath,
		KeyPath:       keyPath,
		BackendAddr:   backendAddr,
		ProxyProtocol: true,
		RelayPin:      relay.Pin(),
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go agent.Run(ctx)

	waitForRoute(t, relay, "api.example.test")

	if relay.HasRoute("a.b.example.test") {
		t.Fatal("wildcard must not match multi-label subdomain")
	}
	if relay.HasRoute("example.test") {
		t.Fatal("wildcard must not match apex domain")
	}

	reply, localAddr := roundTripClient(t, relay.TLSAddr(), "api.example.test", pki.rootPool, "wild")
	want := fmt.Sprintf("from-C|peer=%s|echo=wild", localAddr)
	if reply != want {
		t.Fatalf("got %q, want %q", reply, want)
	}
}

func TestRejectUntrustedAgentAndWrongPin(t *testing.T) {
	trustedPKI := newTestPKI(t)
	roguePKI := newTestPKI(t)
	rogueCert, rogueKey, _ := roguePKI.issueServerOnlyCert(t, t.TempDir(), "victim.domain.com")
	goodCert, goodKey, _ := trustedPKI.issueServerOnlyCert(t, t.TempDir(), "good.domain.com")

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	relay, err := NewRelay(RelayConfig{
		TLSAddr:   "127.0.0.1:0",
		QUICAddr:  "127.0.0.1:0",
		Roots:     trustedPKI.rootPool,
		VerifyDNS: false,
		Logger:    testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	// Rogue agent with cert from an untrusted CA must be rejected by relay.
	// In TLS 1.3 / QUIC, DialAddr may return before the server's bad_certificate
	// alert arrives, so the rejection surfaces either on dial or immediately on
	// AcceptStream.
	rogueAgent, err := NewAgent(AgentConfig{
		RelayAddr:   relay.QUICAddr(),
		CertPath:    rogueCert,
		KeyPath:     rogueKey,
		BackendAddr: "127.0.0.1:1",
		RelayPin:    relay.Pin(),
		Logger:      testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	if conn, cleanup, err := rogueAgent.dial(ctx); err == nil {
		defer cleanup()
		acceptCtx, acceptCancel := context.WithTimeout(ctx, 3*time.Second)
		defer acceptCancel()
		_, streamErr := conn.AcceptStream(acceptCtx)
		if streamErr == nil || acceptCtx.Err() != nil {
			t.Fatalf("expected relay to reject rogue agent with TLS alert, got err=%v", streamErr)
		}
	}
	if relay.HasRoute("victim.domain.com") {
		t.Fatal("rogue agent registered a route")
	}

	// Legit agent with wrong relay pin must refuse the relay
	wrongPinAgent, err := NewAgent(AgentConfig{
		RelayAddr:   relay.QUICAddr(),
		CertPath:    goodCert,
		KeyPath:     goodKey,
		BackendAddr: "127.0.0.1:1",
		RelayPin:    strings.Repeat("0", 64),
		Logger:      testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, cleanup, err := wrongPinAgent.dial(ctx); err == nil {
		cleanup()
		t.Fatal("expected agent to reject relay with mismatched pin")
	}
}

func TestRouteSupersedeOnReconnect(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, leafTLS := pki.issueServerOnlyCert(t, t.TempDir(), "reconn.domain.com")

	backendAddr, stopBackend := startTLSBackend(t, leafTLS, true)
	defer stopBackend()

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

	agent1Ctx, cancel1 := context.WithCancel(ctx)
	agent1, err := NewAgent(AgentConfig{
		RelayAddr:     relay.QUICAddr(),
		CertPath:      certPath,
		KeyPath:       keyPath,
		BackendAddr:   backendAddr,
		ProxyProtocol: true,
		RelayPin:      relay.Pin(),
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go agent1.Run(agent1Ctx)
	waitForRoute(t, relay, "reconn.domain.com")

	// Start a second agent claiming the same domain before stopping the first
	agent2, err := NewAgent(AgentConfig{
		RelayAddr:     relay.QUICAddr(),
		CertPath:      certPath,
		KeyPath:       keyPath,
		BackendAddr:   backendAddr,
		ProxyProtocol: true,
		RelayPin:      relay.Pin(),
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go agent2.Run(ctx)

	// Wait briefly for agent2 to connect and supersede agent1, then drop agent1
	time.Sleep(150 * time.Millisecond)
	cancel1()
	time.Sleep(150 * time.Millisecond)

	// Route must still belong to agent2 and serve traffic
	reply, localAddr := roundTripClient(t, relay.TLSAddr(), "reconn.domain.com", pki.rootPool, "still-up")
	want := fmt.Sprintf("from-C|peer=%s|echo=still-up", localAddr)
	if reply != want {
		t.Fatalf("got %q, want %q", reply, want)
	}
}

func TestIdleTimeout(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, leafTLS := pki.issueServerOnlyCert(t, t.TempDir(), "idle.domain.com")

	// Backend supports two modes by first byte: 'S' = stay silent forever,
	// 'D' = drip 6 chunks spaced 50ms apart (300ms total, > 150ms idle timeout).
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	tlsConf := &tls.Config{MinVersion: tls.VersionTLS13, Certificates: []tls.Certificate{leafTLS}}
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				if _, _, _, err := readProxyV2(conn); err != nil {
					return
				}
				tc := tls.Server(conn, tlsConf)
				if err := tc.Handshake(); err != nil {
					return
				}
				defer tc.Close()
				var mode [1]byte
				if _, err := io.ReadFull(tc, mode[:]); err != nil {
					return
				}
				switch mode[0] {
				case 'S':
					_, _ = io.Copy(io.Discard, tc)
				case 'D':
					for range 6 {
						time.Sleep(50 * time.Millisecond)
						if _, err := tc.Write([]byte("x")); err != nil {
							return
						}
					}
				}
			}(c)
		}
	}()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	const idle = 150 * time.Millisecond
	relay, err := NewRelay(RelayConfig{
		TLSAddr:     "127.0.0.1:0",
		QUICAddr:    "127.0.0.1:0",
		Roots:       pki.rootPool,
		VerifyDNS:   false,
		IdleTimeout: idle,
		Logger:      testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	agent, err := NewAgent(AgentConfig{
		RelayAddr:     relay.QUICAddr(),
		CertPath:      certPath,
		KeyPath:       keyPath,
		BackendAddr:   ln.Addr().String(),
		ProxyProtocol: true,
		RelayPin:      relay.Pin(),
		IdleTimeout:   idle,
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go agent.Run(ctx)

	waitForRoute(t, relay, "idle.domain.com")

	// 1. Silent connection must be reaped shortly after idle timeout.
	c1, err := tls.Dial("tcp", relay.TLSAddr(), &tls.Config{ServerName: "idle.domain.com", RootCAs: pki.rootPool})
	if err != nil {
		t.Fatal(err)
	}
	defer c1.Close()
	if _, err := c1.Write([]byte("S")); err != nil {
		t.Fatal(err)
	}
	start := time.Now()
	_ = c1.SetReadDeadline(time.Now().Add(2 * time.Second))
	buf := make([]byte, 16)
	_, err = c1.Read(buf)
	elapsed := time.Since(start)
	if err == nil {
		t.Fatal("expected silent connection to be closed")
	}
	if elapsed < idle/2 || elapsed > time.Second {
		t.Fatalf("silent connection closed after %s, expected ~%s", elapsed, idle)
	}

	// 2. Unidirectional active stream (C->A only) must survive past idle timeout.
	c2, err := tls.Dial("tcp", relay.TLSAddr(), &tls.Config{ServerName: "idle.domain.com", RootCAs: pki.rootPool})
	if err != nil {
		t.Fatal(err)
	}
	defer c2.Close()
	if _, err := c2.Write([]byte("D")); err != nil {
		t.Fatal(err)
	}
	_ = c2.SetReadDeadline(time.Now().Add(2 * time.Second))
	got, err := io.ReadAll(c2)
	if err != nil {
		t.Fatalf("active unidirectional stream failed: %v", err)
	}
	if string(got) != "xxxxxx" {
		t.Fatalf("got %q, want %q", string(got), "xxxxxx")
	}
}

func TestIPv6EndToEnd(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, leafTLS := pki.issueServerOnlyCert(t, t.TempDir(), "v6.domain.com")

	backendAddr, stopBackend := startTLSBackend(t, leafTLS, true)
	defer stopBackend()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	relay, err := NewRelay(RelayConfig{
		TLSAddr:   "[::1]:0",
		QUICAddr:  "[::1]:0",
		Roots:     pki.rootPool,
		VerifyDNS: false,
		Logger:    testLog(t),
	})
	if err != nil {
		t.Skipf("IPv6 loopback unavailable: %v", err)
	}
	go relay.Run(ctx)

	agent, err := NewAgent(AgentConfig{
		RelayAddr:     relay.QUICAddr(),
		CertPath:      certPath,
		KeyPath:       keyPath,
		BackendAddr:   backendAddr,
		ProxyProtocol: true,
		RelayPin:      relay.Pin(),
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go agent.Run(ctx)

	waitForRoute(t, relay, "v6.domain.com")

	reply, localAddr := roundTripClient(t, relay.TLSAddr(), "v6.domain.com", pki.rootPool, "hello-v6")
	if !strings.HasPrefix(localAddr, "[::1]:") {
		t.Fatalf("expected IPv6 client addr, got %q", localAddr)
	}
	want := fmt.Sprintf("from-C|peer=%s|echo=hello-v6", localAddr)
	if reply != want {
		t.Fatalf("got %q, want %q", reply, want)
	}
}

func TestPersistentRelayKey(t *testing.T) {
	keyPath := filepath.Join(t.TempDir(), "relay.key")

	// First startup generates relay.key with 0600 permissions.
	r1, err := NewRelay(RelayConfig{
		TLSAddr:  "127.0.0.1:0",
		QUICAddr: "127.0.0.1:0",
		KeyPath:  keyPath,
		Logger:   testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	pin1 := r1.Pin()
	_ = r1.tcpListener.Close()
	_ = r1.quicListener.Close()

	info, err := os.Stat(keyPath)
	if err != nil {
		t.Fatalf("expected relay.key to be created: %v", err)
	}
	if mode := info.Mode().Perm(); mode != 0600 {
		t.Fatalf("relay.key perms = %o, want 0600", mode)
	}

	// Second startup reuses relay.key and produces the exact same SPKI pin.
	r2, err := NewRelay(RelayConfig{
		TLSAddr:  "127.0.0.1:0",
		QUICAddr: "127.0.0.1:0",
		KeyPath:  keyPath,
		Logger:   testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	pin2 := r2.Pin()
	_ = r2.tcpListener.Close()
	_ = r2.quicListener.Close()

	if pin2 != pin1 {
		t.Fatalf("pin changed across restart: %s != %s", pin2, pin1)
	}
}

func TestAllowSuffix(t *testing.T) {
	pki := newTestPKI(t)
	mixedCert, mixedKey, _ := pki.issueServerOnlyCert(t, t.TempDir(), "app.whatever.com", "whatever.com", "stranger.other.com")
	badCert, badKey, _ := pki.issueServerOnlyCert(t, t.TempDir(), "evilwhatever.com")

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	relay, err := NewRelay(RelayConfig{
		TLSAddr:       "127.0.0.1:0",
		QUICAddr:      "127.0.0.1:0",
		Roots:         pki.rootPool,
		AllowSuffixes: []string{".whatever.com"},
		VerifyDNS:     false,
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	// Mixed cert: allowed SANs register, disallowed SAN is ignored.
	goodAgent, err := NewAgent(AgentConfig{
		RelayAddr:   relay.QUICAddr(),
		CertPath:    mixedCert,
		KeyPath:     mixedKey,
		BackendAddr: "127.0.0.1:1",
		RelayPin:    relay.Pin(),
		Logger:      testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go goodAgent.Run(ctx)
	waitForRoute(t, relay, "app.whatever.com")

	if !relay.HasRoute("whatever.com") {
		t.Fatal("expected apex whatever.com to be allowed")
	}
	if relay.HasRoute("stranger.other.com") {
		t.Fatal("disallowed SAN stranger.other.com must not be registered")
	}

	// Lookalike suffix must be rejected by relay.
	badAgent, err := NewAgent(AgentConfig{
		RelayAddr:   relay.QUICAddr(),
		CertPath:    badCert,
		KeyPath:     badKey,
		BackendAddr: "127.0.0.1:1",
		RelayPin:    relay.Pin(),
		Logger:      testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	if conn, cleanup, err := badAgent.dial(ctx); err == nil {
		defer cleanup()
		acceptCtx, acceptCancel := context.WithTimeout(ctx, 3*time.Second)
		defer acceptCancel()
		_, streamErr := conn.AcceptStream(acceptCtx)
		if streamErr == nil || acceptCtx.Err() != nil {
			t.Fatalf("expected relay to reject evilwhatever.com, got err=%v", streamErr)
		}
	}
	if relay.HasRoute("evilwhatever.com") {
		t.Fatal("evilwhatever.com must not be registered")
	}
}

func TestHTTPRedirect(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	relay, err := NewRelay(RelayConfig{
		TLSAddr:       "127.0.0.1:0",
		QUICAddr:      "127.0.0.1:0",
		HTTPAddr:      "127.0.0.1:0",
		AllowSuffixes: []string{".whatever.com"},
		VerifyDNS:     false,
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	client := &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}

	// Allowed host with :80 stripped -> 301 to HTTPS preserving path & query.
	req, _ := http.NewRequest("GET", "http://"+relay.HTTPAddr()+"/hello?a=1", nil)
	req.Host = "app.whatever.com:80"
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusMovedPermanently {
		t.Fatalf("status = %d, want 301", resp.StatusCode)
	}
	if loc := resp.Header.Get("Location"); loc != "https://app.whatever.com/hello?a=1" {
		t.Fatalf("Location = %q, want https://app.whatever.com/hello?a=1", loc)
	}

	// Disallowed host -> 404 (not an open redirector).
	req2, _ := http.NewRequest("GET", "http://"+relay.HTTPAddr()+"/hello", nil)
	req2.Host = "other.com"
	resp2, err := client.Do(req2)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp2.Body.Close()
	if resp2.StatusCode != http.StatusNotFound {
		t.Fatalf("status = %d, want 404", resp2.StatusCode)
	}
}

type syncLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func TestRelayDNSVerification(t *testing.T) {
	pki := newTestPKI(t)
	relayPubIP := netip.MustParseAddr("203.0.113.10")
	otherIP := netip.MustParseAddr("198.51.100.99")

	dnsRecords := map[string][]netip.Addr{
		"good.domain.com":         {relayPubIP},
		"wrong.domain.com":        {otherIP},
		"_bouncer-check.wild.org": {relayPubIP},
		"apexwild.org":            {relayPubIP},
		"badwild.org":             {otherIP},
	}

	var logBuf syncLogBuffer
	logger := log.New(&logBuf, "", 0)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	relay, err := NewRelay(RelayConfig{
		TLSAddr:   "127.0.0.1:0",
		QUICAddr:  "127.0.0.1:0",
		Roots:     pki.rootPool,
		VerifyDNS: true,
		PublicIPs: []netip.Addr{relayPubIP},
		LookupIP: func(_ context.Context, host string) ([]netip.Addr, error) {
			if ips, ok := dnsRecords[host]; ok {
				return ips, nil
			}
			return nil, fmt.Errorf("nxdomain: %s", host)
		},
		Logger: logger,
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	// 1. Refused domain: DNS points elsewhere -> exact refusal log, tunnel closed, no route.
	badCert, badKey, _ := pki.issueServerOnlyCert(t, t.TempDir(), "wrong.domain.com")
	badAgent, err := NewAgent(AgentConfig{
		RelayAddr:   relay.QUICAddr(),
		CertPath:    badCert,
		KeyPath:     badKey,
		BackendAddr: "127.0.0.1:1",
		RelayPin:    relay.Pin(),
		Logger:      testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	conn, cleanup, err := badAgent.dial(ctx)
	if err == nil {
		defer cleanup()
		acceptCtx, acceptCancel := context.WithTimeout(ctx, 3*time.Second)
		defer acceptCancel()
		if _, sErr := conn.AcceptStream(acceptCtx); sErr == nil || acceptCtx.Err() != nil {
			t.Fatalf("expected relay to close refused DNS tunnel, got err=%v", sErr)
		}
	}
	if relay.HasRoute("wrong.domain.com") {
		t.Fatal("wrong.domain.com must not be registered")
	}
	wantRefusal := "a client at 127.0.0.1 representing wrong.domain.com was refused because the dns entries for wrong.domain.com do not point to this host"
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && !strings.Contains(logBuf.String(), wantRefusal) {
		time.Sleep(10 * time.Millisecond)
	}
	if !strings.Contains(logBuf.String(), wantRefusal) {
		t.Fatalf("missing expected DNS refusal log\nwant substring: %q\ngot logs:\n%s", wantRefusal, logBuf.String())
	}

	// 2. Wildcard refused when neither _bouncer-check.<base> nor <base> points to relay.
	badWildCert, badWildKey, _ := pki.issueServerOnlyCert(t, t.TempDir(), "*.badwild.org")
	badWildAgent, err := NewAgent(AgentConfig{
		RelayAddr:   relay.QUICAddr(),
		CertPath:    badWildCert,
		KeyPath:     badWildKey,
		BackendAddr: "127.0.0.1:1",
		RelayPin:    relay.Pin(),
		Logger:      testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	if wConn, wCleanup, err := badWildAgent.dial(ctx); err == nil {
		defer wCleanup()
		acceptCtx, acceptCancel := context.WithTimeout(ctx, 3*time.Second)
		defer acceptCancel()
		_, _ = wConn.AcceptStream(acceptCtx)
	}
	wantWildRefusal := "a client at 127.0.0.1 representing *.badwild.org was refused because the dns entries for *.badwild.org do not point to this host"
	deadline = time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) && !strings.Contains(logBuf.String(), wantWildRefusal) {
		time.Sleep(10 * time.Millisecond)
	}
	if !strings.Contains(logBuf.String(), wantWildRefusal) {
		t.Fatalf("missing wildcard DNS refusal log\nwant substring: %q\ngot logs:\n%s", wantWildRefusal, logBuf.String())
	}

	// 3. Mixed cert: good.domain.com, *.wild.org (_bouncer-check match), *.apexwild.org (apex match),
	// and unmapped.domain.com (refused) -> valid ones register, refused one excluded and logged.
	mixedCert, mixedKey, mixedTLS := pki.issueServerOnlyCert(t, t.TempDir(),
		"good.domain.com", "*.wild.org", "*.apexwild.org", "unmapped.domain.com")
	backendAddr, stopBackend := startTLSBackend(t, mixedTLS, true)
	defer stopBackend()

	goodAgent, err := NewAgent(AgentConfig{
		RelayAddr:     relay.QUICAddr(),
		CertPath:      mixedCert,
		KeyPath:       mixedKey,
		BackendAddr:   backendAddr,
		ProxyProtocol: true,
		RelayPin:      relay.Pin(),
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go goodAgent.Run(ctx)

	waitForRoute(t, relay, "good.domain.com")
	if !relay.HasRoute("sub.wild.org") {
		t.Fatal("expected *.wild.org to match via _bouncer-check.wild.org")
	}
	if !relay.HasRoute("sub.apexwild.org") {
		t.Fatal("expected *.apexwild.org to match via apexwild.org")
	}
	if relay.HasRoute("unmapped.domain.com") {
		t.Fatal("unmapped.domain.com must not be registered")
	}

	reply, localAddr := roundTripClient(t, relay.TLSAddr(), "good.domain.com", pki.rootPool, "dns-ok")
	want := fmt.Sprintf("from-C|peer=%s|echo=dns-ok", localAddr)
	if reply != want {
		t.Fatalf("got %q, want %q", reply, want)
	}
}

func TestRelayConnectDisconnectAndStatsLogging(t *testing.T) {
	pki := newTestPKI(t)
	certPath, keyPath, leafTLS := pki.issueServerOnlyCert(t, t.TempDir(), "stats.domain.com")

	backendAddr, stopBackend := startTLSBackend(t, leafTLS, true)
	defer stopBackend()

	var logBuf syncLogBuffer
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	relay, err := NewRelay(RelayConfig{
		TLSAddr:       "127.0.0.1:0",
		QUICAddr:      "127.0.0.1:0",
		Roots:         pki.rootPool,
		VerifyDNS:     false,
		StatsInterval: 50 * time.Millisecond,
		Logger:        log.New(&logBuf, "", 0),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	agent, err := NewAgent(AgentConfig{
		RelayAddr:     relay.QUICAddr(),
		CertPath:      certPath,
		KeyPath:       keyPath,
		BackendAddr:   backendAddr,
		ProxyProtocol: true,
		RelayPin:      relay.Pin(),
		Logger:        testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go agent.Run(ctx)

	waitForRoute(t, relay, "stats.domain.com")

	reply, _ := roundTripClient(t, relay.TLSAddr(), "stats.domain.com", pki.rootPool, "hello-stats")
	if !strings.HasSuffix(reply, "|echo=hello-stats") {
		t.Fatalf("unexpected reply: %q", reply)
	}

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		logs := logBuf.String()
		if strings.Contains(logs, "-> stats.domain.com connected") &&
			strings.Contains(logs, "-> stats.domain.com disconnected in=") &&
			strings.Contains(logs, "stats: active=") &&
			strings.Contains(logs, "total_conns=1") {
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("expected connect, disconnect, and stats logs; got:\n%s", logBuf.String())
}

func TestSecurityHardening(t *testing.T) {
	// 1. PROXY v2 rejects LOCAL command and trailing TLV payload bytes.
	localHdr := make([]byte, 16)
	copy(localHdr[:12], proxyV2Sig[:])
	localHdr[12] = proxyV2CmdLocal
	localHdr[13] = 0x00
	if _, _, _, err := readProxyV2(bytes.NewReader(localHdr)); err == nil {
		t.Fatal("expected proxyV2CmdLocal to be rejected")
	}

	extraV4, err := encodeProxyV2(netip.MustParseAddrPort("203.0.113.1:1234"), netip.MustParseAddrPort("198.51.100.1:443"))
	if err != nil {
		t.Fatal(err)
	}
	binary.BigEndian.PutUint16(extraV4[14:16], 16)
	extraV4 = append(extraV4, 0, 0, 0, 0)
	if _, _, _, err := readProxyV2(bytes.NewReader(extraV4)); err == nil {
		t.Fatal("expected extra payload bytes in IPv4 PROXY v2 to be rejected")
	}

	// 2. SNI caps record count (>16 records) and total wire bytes, and rejects whitespace.
	hello := captureRealClientHello(t, "app.example.com")
	payload := hello[5:]
	var manyRecs bytes.Buffer
	for i := 0; i < maxTLSRecords+1 && i < len(payload); i++ {
		manyRecs.Write([]byte{0x16, 0x03, 0x01, 0x00, 0x01, payload[i]})
	}
	if _, _, err := peekClientHello(bytes.NewReader(manyRecs.Bytes()), maxTLSRecordLen); err == nil {
		t.Fatal("expected >16 TLS records to be rejected")
	}
	if _, _, err := peekClientHello(bytes.NewReader(hello), len(hello)-1); err == nil {
		t.Fatal("expected total wire byte cap to reject ClientHello")
	}
	// Whitespace in SNI extension must be rejected (no TrimSpace).
	badSNIExt := []byte{0x00, 0x0d, 0x00, 0x00, 0x0a, ' ', 'a', '.', 'b', '.', 'c', 'o', 'm', ' ', ' '}
	if _, err := parseSNIExtension(badSNIExt); err == nil {
		t.Fatal("expected SNI with spaces to be rejected")
	}

	// 3. RFC 1123 hostname validation.
	for _, bad := range []string{"", "-a.com", "a-.com", "a_b.com", "a..b.com", "*.com", "*.*.example.com", "a.*.example.com", "foo bar"} {
		if validRouteName(bad) {
			t.Fatalf("expected validRouteName(%q) == false", bad)
		}
	}
	for _, good := range []string{"example.com", "a-1.example.com", "*.example.com"} {
		if !validRouteName(good) {
			t.Fatalf("expected validRouteName(%q) == true", good)
		}
	}

	// 4. Conflicting relay TLS flags rejected on Agent.
	pki := newTestPKI(t)
	certPath, keyPath, _ := pki.issueServerOnlyCert(t, t.TempDir(), "conflict.example.com")
	if _, err := NewAgent(AgentConfig{
		RelayAddr:     "127.0.0.1:4443",
		CertPath:      certPath,
		KeyPath:       keyPath,
		BackendAddr:   "127.0.0.1:8443",
		RelayPin:      strings.Repeat("a", 64),
		InsecureRelay: true,
	}); err == nil {
		t.Fatal("expected error for conflicting -relay-pin and -insecure-relay")
	}

	// 5. Strict HTTP redirector requires HasRoute when AllowSuffixes is empty and rejects bad host / bad URI.
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	relay, err := NewRelay(RelayConfig{
		TLSAddr:   "127.0.0.1:0",
		QUICAddr:  "127.0.0.1:0",
		HTTPAddr:  "127.0.0.1:0",
		Roots:     pki.rootPool,
		VerifyDNS: false,
		Logger:    testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	go relay.Run(ctx)

	if relay.HasRoute("*.example.com") {
		t.Fatal("lookup must reject wildcard SNI")
	}

	client := &http.Client{
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	req, _ := http.NewRequest("GET", "http://"+relay.HTTPAddr()+"/test", nil)
	req.Host = "unclaimed.example.com"
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("unclaimed host status = %d, want 404", resp.StatusCode)
	}

	reqBad, _ := http.NewRequest("GET", "http://"+relay.HTTPAddr()+"/test", nil)
	reqBad.Host = "bad_host.example.com"
	respBad, err := client.Do(reqBad)
	if err != nil {
		t.Fatal(err)
	}
	_ = respBad.Body.Close()
	if respBad.StatusCode != http.StatusBadRequest {
		t.Fatalf("bad host status = %d, want 400", respBad.StatusCode)
	}
}

func TestRelayClosesTunnelOnCertExpiry(t *testing.T) {
	pki := newTestPKI(t)
	dir := t.TempDir()

	leafKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	leafTmpl := &x509.Certificate{
		SerialNumber: big.NewInt(999),
		Subject:      pkix.Name{CommonName: "short.domain.com"},
		DNSNames:     []string{"short.domain.com"},
		NotBefore:    now.Add(-time.Minute),
		NotAfter:     now.Truncate(time.Second).Add(2 * time.Second),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	leafDER, err := x509.CreateCertificate(rand.Reader, leafTmpl, pki.interCrt, &leafKey.PublicKey, pki.interKey)
	if err != nil {
		t.Fatal(err)
	}
	certPath := filepath.Join(dir, "fullchain.pem")
	keyPath := filepath.Join(dir, "privkey.pem")
	var certPEM bytes.Buffer
	_ = pem.Encode(&certPEM, &pem.Block{Type: "CERTIFICATE", Bytes: leafDER})
	_ = pem.Encode(&certPEM, &pem.Block{Type: "CERTIFICATE", Bytes: pki.interDER})
	if err := os.WriteFile(certPath, certPEM.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}
	keyDER, _ := x509.MarshalECPrivateKey(leafKey)
	if err := os.WriteFile(keyPath, pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER}), 0600); err != nil {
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

	agent, err := NewAgent(AgentConfig{
		RelayAddr:   relay.QUICAddr(),
		CertPath:    certPath,
		KeyPath:     keyPath,
		BackendAddr: "127.0.0.1:1",
		RelayPin:    relay.Pin(),
		Logger:      testLog(t),
	})
	if err != nil {
		t.Fatal(err)
	}
	conn, cleanup, err := agent.dial(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer cleanup()

	waitForRoute(t, relay, "short.domain.com")

	acceptCtx, acceptCancel := context.WithTimeout(ctx, 3*time.Second)
	defer acceptCancel()
	if _, err := conn.AcceptStream(acceptCtx); err == nil || acceptCtx.Err() != nil {
		t.Fatalf("expected tunnel to close upon cert expiry, got err=%v", err)
	}
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) && relay.HasRoute("short.domain.com") {
		time.Sleep(10 * time.Millisecond)
	}
	if relay.HasRoute("short.domain.com") {
		t.Fatal("expired tunnel route was not unregistered")
	}
}
