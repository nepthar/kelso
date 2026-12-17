package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/nepthar/kelso/bouncer/proxyproto"
	"github.com/nepthar/kelso/bouncer/relay"
	"github.com/nepthar/kelso/bouncer/testkit"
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

			relayLog, relayLines := testkit.Logger(t, "relay: ")
			r, err := relay.New(relay.Config{TLSAddr: addr, QUICAddr: addr, Key: testkit.Key, Logger: relayLog})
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
			agentLog, agentLines := testkit.Logger(t, "agent: ")
			agentDone := make(chan error, 1)
			t.Setenv(keyEnv, testkit.Key)
			go func() {
				agentDone <- runAgent(ctx, []string{
					"-relay", r.QUICAddr(),
					"-cert", certPath, "-key", keyPath, "-backend", backend.Addr().String(), "-skip-caa",
				}, agentLog)
			}()
			defer func() { cancel(); <-agentDone }()

			clientCert := pki.Issue(t, "client.example.test")
			clientLog, clientLines := testkit.Logger(t, "client: ")
			client, err := tunnel.New(tunnel.Config{
				Relay:       r.QUICAddr(),
				Key:         testkit.Key,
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
			if _, set := os.LookupEnv(keyEnv); set {
				t.Error("the agent left " + keyEnv + " in its environment")
			}
			for _, lines := range []*testkit.Lines{relayLines, agentLines, clientLines} {
				if lines.Contains(testkit.Key) {
					t.Errorf("the key was logged: %s", lines)
				}
			}
		})
	}
}

func TestStartupRefusals(t *testing.T) {
	pki := testkit.New(t)
	certPath, keyPath := testkit.WriteFiles(t, t.TempDir(), pki.Issue(t, "a.example.test"))
	agent := []string{"-relay", "127.0.0.1:4443", "-cert", certPath, "-key", keyPath, "-backend", "127.0.0.1:8443", "-skip-caa"}
	loopback := []string{"-tls", "127.0.0.1:0", "-quic", "127.0.0.1:0", "-http", ""}
	const short = "short-secret-value"
	cases := []struct {
		name string
		key  string // unset if empty
		run  func(context.Context, []string, *log.Logger) error
		args []string
		want string
	}{
		{"relay without a key", "", runRelay, loopback, "BOUNCER_KEY is not set; make a key with: openssl rand -hex 32"},
		{"relay with a short key", short, runRelay, loopback, "BOUNCER_KEY: the key must be at least 32 characters; make one with: openssl rand -hex 32"},
		{"agent without a key", "", runAgent, agent, "BOUNCER_KEY is not set"},
		{"agent with a short key", short, runAgent, agent, "at least 32 characters"},
		{"a blank suffix", testkit.Key, runRelay, append([]string{"-allow-suffix", ""}, loopback...), "holds no domain"},
		{"a suffix of commas", testkit.Key, runRelay, append([]string{"-allow-suffix", ","}, loopback...), "holds no domain"},
		{"-public-ip without a suffix", testkit.Key, runRelay, append([]string{"-public-ip", "203.0.113.10"}, loopback...), "only apply with -allow-suffix"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if tc.key != "" {
				t.Setenv(keyEnv, tc.key)
			} else {
				t.Setenv(keyEnv, "")
				_ = os.Unsetenv(keyEnv)
			}
			err := tc.run(context.Background(), tc.args, nil)
			if err == nil || !strings.Contains(err.Error(), tc.want) || !errors.As(err, new(*refusal)) {
				t.Fatalf("got %v, want a refusal containing %q", err, tc.want)
			}
			if strings.Contains(err.Error(), short) {
				t.Fatal("the refusal repeats the key")
			}
			if _, set := os.LookupEnv(keyEnv); set {
				t.Fatal(keyEnv + " was left in the environment")
			}
		})
	}
	if _, err := relay.New(relay.Config{Key: short}); err == nil || strings.Contains(err.Error(), short) {
		t.Errorf("relay.New with a short key: %v", err)
	}
	if _, err := tunnel.New(tunnel.Config{Relay: "relay.test:4443", Key: short, Certificate: func(context.Context) (*tls.Certificate, error) { return nil, nil },
		CheckCAA: func(context.Context, string) error { return nil }}); err == nil || strings.Contains(err.Error(), short) {
		t.Errorf("tunnel.New with a short key: %v", err)
	}
}

func TestAgentRefusesToStartWithoutAccount(t *testing.T) {
	t.Setenv(keyEnv, testkit.Key)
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

func TestAgentTimeout(t *testing.T) {
	for _, condition := range []string{"idle", "stalled write with reverse traffic"} {
		t.Run(condition, func(t *testing.T) {
			visitor, client := net.Pipe()
			backend, server := net.Pipe()
			defer client.Close()
			defer server.Close()

			done := make(chan struct{})
			go func() {
				pipeToBackend(context.Background(), visitor, backend, 150*time.Millisecond)
				close(done)
			}()
			if condition != "idle" {
				// The server sends data but never reads the client's write.
				go func() { _, _ = client.Write([]byte("stalled payload")) }()
				go func() { _, _ = io.Copy(io.Discard, client) }()
				go func() {
					tick := time.NewTicker(30 * time.Millisecond)
					defer tick.Stop()
					for range tick.C {
						if _, err := server.Write([]byte("x")); err != nil {
							return
						}
					}
				}()
			}
			select {
			case <-done:
			case <-time.After(2 * time.Second):
				t.Fatal("agent kept the connection open")
			}
		})
	}
}
