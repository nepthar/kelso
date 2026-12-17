package main

import (
	"context"
	"crypto/tls"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"os"
	"strings"
	"time"

	"github.com/nepthar/kelso/bouncer/caa"
	"github.com/nepthar/kelso/bouncer/proxyproto"
	"github.com/nepthar/kelso/bouncer/relay"
	"github.com/nepthar/kelso/bouncer/sni"
	"github.com/nepthar/kelso/bouncer/tunnel"
)

const certPoll = time.Minute

const missingAccount = `-acme-account is required: CAA records must limit issuance to your ACME account, and the agent checks them before registering a name.
Give the account URI your certificates are issued under, for example:
  certbot:  certbot show_account (the "Account URL")
  lego:     the "uri" under "registration" in .lego/accounts/<server>/<email>/account.json
or pass -skip-caa to start without checking CAA records`

func runAgent(ctx context.Context, args []string, logger *log.Logger) error {
	key := takeKey()
	fs := flag.NewFlagSet("agent", flag.ContinueOnError)
	relayAddr := fs.String("relay", "", "relay QUIC address, e.g. relay.example.com:43010 (required)")
	certPath := fs.String("cert", "", "PEM certificate chain for the names to register (required)")
	keyPath := fs.String("key", "", "PEM private key for -cert (required)")
	backend := fs.String("backend", "", "local TLS server, e.g. 127.0.0.1:8443 (required)")
	proxyProtocol := fs.Bool("proxy-protocol", true, "send a PROXY v2 header with the visitor's address to -backend")
	idle := fs.Duration("idle", relay.DefaultIdleTimeout, "close a visitor connection idle or stuck this long (0 disables)")
	acmeAccount := fs.String("acme-account", "", "ACME account URI the certificate was issued under; CAA must name it")
	caaIssuer := fs.String("caa-issuer", "letsencrypt.org", "the only CA domain CAA may allow to issue; it must enforce validationmethods and accounturi")
	caaResolvers := fs.String("caa-resolvers", strings.Join(caa.Public.Servers, ","), "comma-separated DNS servers (host:port) for CAA lookups")
	skipCAA := fs.Bool("skip-caa", false, "register names without checking their CAA records")
	if err := parse(fs, args); err != nil {
		return err
	}
	if err := checkKey(key); err != nil {
		return err
	}
	switch {
	case *relayAddr == "" || *certPath == "" || *keyPath == "" || *backend == "":
		return refuse(errors.New("-relay, -cert, -key and -backend are required"))
	case *acmeAccount == "" && !*skipCAA:
		return refuse(errors.New(missingAccount))
	case *idle < 0:
		return refuse(errors.New("-idle must not be negative"))
	}

	cert, err := loadCert(*certPath, *keyPath)
	if err != nil {
		return err
	}
	checkCAA := func(context.Context, string) error { return nil }
	if !*skipCAA {
		resolver := &caa.Resolver{Servers: splitList(*caaResolvers)}
		checkCAA = func(ctx context.Context, name string) error {
			return caa.Check(ctx, resolver, name, *caaIssuer, *acmeAccount)
		}
	}
	client, err := tunnel.New(tunnel.Config{
		Relay:       *relayAddr,
		Key:         key,
		Certificate: func(context.Context) (*tls.Certificate, error) { return loadCert(*certPath, *keyPath) },
		Names:       certNames(cert),
		CheckCAA:    checkCAA,
		Logger:      logger,
	})
	if err != nil {
		return err
	}

	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	go watchCert(ctx, client, *certPath, *keyPath, logger)
	done := make(chan error, 1)
	go func() { done <- client.Run(ctx) }()
	logger.Printf("forwarding visitors to %s (proxy-protocol=%v)", *backend, *proxyProtocol)
	for {
		conn, err := client.Accept()
		if err != nil {
			return <-done
		}
		go forward(ctx, conn, *backend, *proxyProtocol, *idle, logger)
	}
}

func loadCert(certPath, keyPath string) (*tls.Certificate, error) {
	cert, err := tls.LoadX509KeyPair(certPath, keyPath)
	if err != nil {
		return nil, fmt.Errorf("load -cert and -key: %w", err)
	}
	return &cert, nil
}

func certNames(cert *tls.Certificate) []string {
	var names []string
	for _, n := range cert.Leaf.DNSNames {
		if n = sni.Normalize(n); sni.ValidName(n) {
			names = append(names, n)
		}
	}
	return names
}

// watchCert redials when the certificate files change, so a renewal reaches
// the relay before the old certificate expires.
func watchCert(ctx context.Context, client *tunnel.Client, certPath, keyPath string, logger *log.Logger) {
	stamp := func() string {
		var s string
		for _, p := range []string{certPath, keyPath} {
			if info, err := os.Stat(p); err == nil {
				s += info.ModTime().String() + "/"
			}
		}
		return s
	}
	last := stamp()
	t := time.NewTicker(certPoll)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		if now := stamp(); now != last {
			cert, err := loadCert(certPath, keyPath)
			if err != nil {
				logger.Printf("certificate files changed but can't be used yet: %v", err)
				continue
			}
			last = now
			if err := client.Set(certNames(cert), nil); err != nil {
				logger.Printf("renewed certificate: %v", err)
			}
			client.CertificateChanged()
		}
	}
}

func forward(ctx context.Context, visitor net.Conn, backend string, proxyProtocol bool, idle time.Duration, logger *log.Logger) {
	conn, err := (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "tcp", backend)
	if err != nil {
		logger.Printf("visitor %s: cannot reach -backend: %v", visitor.RemoteAddr(), err)
		_ = visitor.Close()
		return
	}
	if proxyProtocol {
		header, err := proxyproto.Encode(visitor.RemoteAddr().(*net.TCPAddr).AddrPort(), visitor.LocalAddr().(*net.TCPAddr).AddrPort())
		if err == nil {
			_ = conn.SetWriteDeadline(time.Now().Add(5 * time.Second))
			_, err = conn.Write(header)
			_ = conn.SetWriteDeadline(time.Time{})
		}
		if err != nil {
			logger.Printf("visitor %s: PROXY header to -backend: %v", visitor.RemoteAddr(), err)
			_ = conn.Close()
			_ = visitor.Close()
			return
		}
	}
	pipeToBackend(ctx, visitor, conn, idle)
}

func pipeToBackend(ctx context.Context, visitor, backend net.Conn, idle time.Duration) {
	if idle == 0 {
		tunnel.Pipe(ctx, visitor, backend, nil)
		return
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	timer := time.AfterFunc(idle, cancel)
	defer timer.Stop()
	tunnel.Pipe(ctx, visitor, backend, &agentTimeout{visitor, backend, idle, timer})
}

type agentTimeout struct {
	visitor, backend net.Conn
	idle             time.Duration
	timer            *time.Timer
}

func (a *agentTimeout) Writing(_ context.Context, toBackend bool, _ int) {
	a.timer.Reset(a.idle)
	dst := a.visitor
	if toBackend {
		dst = a.backend
	}
	// Traffic the other way can keep resetting the idle timer during a blocked write.
	_ = dst.SetWriteDeadline(time.Now().Add(a.idle))
}

func (a *agentTimeout) Written(_ bool, _ int) {
	a.timer.Reset(a.idle)
}
