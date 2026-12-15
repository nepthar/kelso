package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"net"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/internal/testkit"
	"github.com/nepthar/kelso/bouncer/proxyproto"
	"github.com/nepthar/kelso/bouncer/relay"
	"github.com/nepthar/kelso/bouncer/tunnel"
)

// echo answers each line on a TLS connection with "<label>|<peer>|<line>".
func echo(conn net.Conn, peer, label string, cert *tls.Certificate) {
	defer conn.Close()
	tc := tls.Server(conn, &tls.Config{Certificates: []tls.Certificate{*cert}})
	lines := bufio.NewScanner(tc)
	for lines.Scan() {
		if _, err := fmt.Fprintf(tc, "%s|%s|%s\n", label, peer, lines.Text()); err != nil {
			return
		}
	}
}

func roundTrip(t *testing.T, addr, host string, pki *testkit.PKI) (reply, local string) {
	t.Helper()
	conn, err := tls.DialWithDialer(&net.Dialer{Timeout: 5 * time.Second}, "tcp", addr, &tls.Config{ServerName: host, RootCAs: pki.Roots})
	if err != nil {
		t.Fatalf("%s: %v", host, err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))
	fmt.Fprintln(conn, "hello")
	lines := bufio.NewScanner(conn)
	if !lines.Scan() {
		t.Fatalf("%s: no reply: %v", host, lines.Err())
	}
	return lines.Text(), conn.LocalAddr().String()
}

func TestAgentAndClientShareRelay(t *testing.T) {
	for _, addr := range []string{"127.0.0.1:0", "[::1]:0"} {
		t.Run(addr, func(t *testing.T) {
			ln, err := net.Listen("tcp", addr)
			if err != nil {
				t.Skipf("no %s: %v", addr, err)
			}
			_ = ln.Close()
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			pki := testkit.New(t)

			relayLog, _ := testkit.Logger(t, "relay: ")
			r, err := relay.New(relay.Config{TLSAddr: addr, QUICAddr: addr, KeyPath: filepath.Join(t.TempDir(), "relay.key"), Roots: pki.Roots, Logger: relayLog})
			if err != nil {
				t.Fatal(err)
			}
			relayDone := make(chan struct{})
			go func() { _ = r.Run(ctx); close(relayDone) }()
			defer func() { cancel(); <-relayDone }()

			agentCert := pki.Issue(t, "agent.example.test")
			backend, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			defer backend.Close()
			go func() {
				for {
					conn, err := backend.Accept()
					if err != nil {
						return
					}
					src, _, _, err := proxyproto.Read(conn)
					if err != nil {
						_ = conn.Close()
						continue
					}
					go echo(conn, src.String(), "agent", agentCert)
				}
			}()
			certPath, keyPath := testkit.WriteFiles(t, t.TempDir(), agentCert)
			agentLog, _ := testkit.Logger(t, "agent: ")
			agentDone := make(chan error, 1)
			go func() {
				agentDone <- runAgent(ctx, []string{
					"-relay", r.QUICAddr(), "-relay-pin", "sha256:" + r.Pin(),
					"-cert", certPath, "-key", keyPath, "-backend", backend.Addr().String(), "-skip-caa",
				}, agentLog)
			}()
			defer func() { cancel(); <-agentDone }()

			clientCert := pki.Issue(t, "client.example.test")
			clientLog, _ := testkit.Logger(t, "client: ")
			client, err := tunnel.New(tunnel.Config{
				Relay:       r.QUICAddr(),
				RelayPin:    r.Pin(),
				Certificate: func(context.Context) (*tls.Certificate, error) { return clientCert, nil },
				Names:       []string{"client.example.test"},
				CheckCAA:    func(context.Context, string) error { return nil },
				Logger:      clientLog,
			})
			if err != nil {
				t.Fatal(err)
			}
			go func() { _ = client.Run(ctx) }()
			go func() {
				for {
					conn, err := client.Accept()
					if err != nil {
						return
					}
					go echo(conn, conn.RemoteAddr().String(), "client", clientCert)
				}
			}()

			testkit.Eventually(t, "both routes", func() bool {
				return r.HasRoute("agent.example.test") && r.HasRoute("client.example.test")
			})
			for _, who := range []string{"agent", "client"} {
				reply, local := roundTrip(t, r.TLSAddr(), who+".example.test", pki)
				if want := who + "|" + local + "|hello"; reply != want {
					t.Errorf("got %q, want %q", reply, want)
				}
			}
		})
	}
}

func TestAgentRefusesToStartWithoutAccount(t *testing.T) {
	pki := testkit.New(t)
	certPath, keyPath := testkit.WriteFiles(t, t.TempDir(), pki.Issue(t, "a.example.test"))
	err := runAgent(context.Background(), []string{
		"-relay", "127.0.0.1:4443", "-cert", certPath, "-key", keyPath, "-backend", "127.0.0.1:8443",
	}, nil)
	if err == nil || !strings.Contains(err.Error(), "-acme-account is required") || !strings.Contains(err.Error(), "-skip-caa") {
		t.Fatalf("got %v", err)
	}
	if !errors.As(err, new(*refusal)) {
		t.Fatal("a missing -acme-account must exit 2, as a refusal before changing anything")
	}
}
