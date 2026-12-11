package main

import (
	"context"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"log"
	"net"
	"time"

	"github.com/quic-go/quic-go"
)

type AgentConfig struct {
	RelayAddr     string
	CertPath      string
	KeyPath       string
	BackendAddr   string
	ProxyProtocol bool
	RelayPin      string
	RelayCAPath   string
	RelayRoots    *x509.CertPool
	InsecureRelay bool
	IdleTimeout   time.Duration
	Logger        *log.Logger
}

type Agent struct {
	relayAddr     string
	certPath      string
	keyPath       string
	backendAddr   string
	proxyProtocol bool
	relayPin      string
	relayRoots    *x509.CertPool
	insecureRelay bool
	idleTimeout   time.Duration
	log           *log.Logger
}

func NewAgent(cfg AgentConfig) (*Agent, error) {
	if cfg.RelayAddr == "" {
		return nil, errors.New("-relay is required")
	}
	if cfg.CertPath == "" || cfg.KeyPath == "" {
		return nil, errors.New("-cert and -key are required")
	}
	if cfg.BackendAddr == "" {
		return nil, errors.New("-backend is required")
	}
	if cfg.IdleTimeout < 0 {
		return nil, errors.New("idle timeout must not be negative")
	}
	if err := validateRelayTLSFlags(cfg.RelayPin, cfg.RelayCAPath, cfg.RelayRoots, cfg.InsecureRelay); err != nil {
		return nil, err
	}
	if cfg.Logger == nil {
		cfg.Logger = log.Default()
	}

	if _, err := tls.LoadX509KeyPair(cfg.CertPath, cfg.KeyPath); err != nil {
		return nil, fmt.Errorf("load cert/key: %w", err)
	}

	pin, err := parsePin(cfg.RelayPin)
	if err != nil {
		return nil, err
	}

	roots := cfg.RelayRoots
	if roots == nil && cfg.RelayCAPath != "" {
		roots, err = loadRoots(cfg.RelayCAPath)
		if err != nil {
			return nil, err
		}
	}

	return &Agent{
		relayAddr:     cfg.RelayAddr,
		certPath:      cfg.CertPath,
		keyPath:       cfg.KeyPath,
		backendAddr:   cfg.BackendAddr,
		proxyProtocol: cfg.ProxyProtocol,
		relayPin:      pin,
		relayRoots:    roots,
		insecureRelay: cfg.InsecureRelay,
		idleTimeout:   cfg.IdleTimeout,
		log:           cfg.Logger,
	}, nil
}

func (a *Agent) Run(ctx context.Context) error {
	backoff := time.Second
	const maxBackoff = 30 * time.Second

	for {
		connectedFor, err := a.dialAndServe(ctx)
		if ctx.Err() != nil {
			return nil
		}
		if connectedFor > 10*time.Second {
			backoff = time.Second
		}
		a.log.Printf("tunnel disconnected: %v (reconnecting in %s)", err, backoff)

		select {
		case <-ctx.Done():
			return nil
		case <-time.After(backoff):
		}
		backoff = min(backoff*2, maxBackoff)
	}
}

func (a *Agent) dialAndServe(ctx context.Context) (time.Duration, error) {
	conn, cleanup, err := a.dial(ctx)
	if err != nil {
		return 0, err
	}
	defer cleanup()

	connectedAt := time.Now()
	a.log.Printf("connected to relay %s -> backend %s (proxy-protocol=%v)", a.relayAddr, a.backendAddr, a.proxyProtocol)

	for {
		stream, err := conn.AcceptStream(ctx)
		if err != nil {
			return time.Since(connectedAt), err
		}
		go a.handleStream(ctx, stream)
	}
}

func (a *Agent) dial(ctx context.Context) (*quic.Conn, func(), error) {
	cert, err := tls.LoadX509KeyPair(a.certPath, a.keyPath)
	if err != nil {
		return nil, nil, fmt.Errorf("reload cert/key: %w", err)
	}
	return dialRelayQUIC(ctx, a.relayAddr, cert, a.relayPin, a.relayRoots, a.insecureRelay)
}

func dialRelayQUIC(ctx context.Context, relayAddr string, cert tls.Certificate, relayPin string, relayRoots *x509.CertPool, insecureRelay bool) (*quic.Conn, func(), error) {
	tlsConf := &tls.Config{
		MinVersion:   tls.VersionTLS13,
		NextProtos:   []string{alpn},
		Certificates: []tls.Certificate{cert},
	}

	switch {
	case relayPin != "":
		// Pinning verifies the relay's exact SPKI hash instead of a CA chain.
		tlsConf.InsecureSkipVerify = true
		expected := []byte(relayPin)
		tlsConf.VerifyPeerCertificate = func(rawCerts [][]byte, _ [][]*x509.Certificate) error {
			if len(rawCerts) == 0 {
				return errors.New("relay presented no certificate")
			}
			leaf, err := x509.ParseCertificate(rawCerts[0])
			if err != nil {
				return fmt.Errorf("parse relay certificate: %w", err)
			}
			got := spkiPin(leaf)
			if subtle.ConstantTimeCompare([]byte(got), expected) != 1 {
				return fmt.Errorf("relay pin mismatch: got sha256:%s, want sha256:%s", got, relayPin)
			}
			return nil
		}
	case insecureRelay:
		tlsConf.InsecureSkipVerify = true
	default:
		host, _, err := net.SplitHostPort(relayAddr)
		if err != nil {
			return nil, nil, fmt.Errorf("parse relay addr %q: %w", relayAddr, err)
		}
		tlsConf.ServerName = host
		tlsConf.RootCAs = relayRoots
	}

	quicConf := &quic.Config{
		KeepAlivePeriod:       quicKeepAlive,
		MaxIdleTimeout:        quicMaxIdle,
		MaxIncomingStreams:    1024,
		MaxIncomingUniStreams: -1,
	}

	udpAddr, err := net.ResolveUDPAddr("udp", relayAddr)
	if err != nil {
		return nil, nil, fmt.Errorf("resolve relay %q: %w", relayAddr, err)
	}
	// Pick a local UDP socket matching the resolved address family so IPv6
	// relays work (quic.DialAddr binds IPv4zero).
	network := "udp4"
	if udpAddr.IP.To4() == nil {
		network = "udp6"
	}
	udpConn, err := net.ListenUDP(network, nil)
	if err != nil {
		return nil, nil, fmt.Errorf("listen %s: %w", network, err)
	}

	tr := &quic.Transport{Conn: udpConn}
	dialCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	conn, err := tr.Dial(dialCtx, udpAddr, tlsConf, quicConf)
	if err != nil {
		_ = tr.Close()
		_ = udpConn.Close()
		return nil, nil, err
	}
	cleanup := func() {
		_ = conn.CloseWithError(0, "agent shutting down")
		_ = tr.Close()
		_ = udpConn.Close()
	}
	return conn, cleanup, nil
}

func (a *Agent) handleStream(ctx context.Context, stream *quic.Stream) {
	_ = stream.SetReadDeadline(time.Now().Add(5 * time.Second))
	src, _, rawProxy, err := readProxyV2(stream)
	_ = stream.SetReadDeadline(time.Time{})
	if err != nil {
		a.log.Printf("stream %d: %v", stream.StreamID(), err)
		stream.CancelRead(0)
		stream.CancelWrite(0)
		return
	}

	backend, err := (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "tcp", a.backendAddr)
	if err != nil {
		a.log.Printf("client %s -> backend %s: %v", src, a.backendAddr, err)
		stream.CancelRead(0)
		stream.CancelWrite(0)
		return
	}

	if a.proxyProtocol {
		_ = backend.SetWriteDeadline(time.Now().Add(5 * time.Second))
		if _, err := backend.Write(rawProxy); err != nil {
			_ = backend.Close()
			stream.CancelRead(0)
			stream.CancelWrite(0)
			return
		}
		_ = backend.SetWriteDeadline(time.Time{})
	}

	splice(ctx, backend, stream, a.idleTimeout, nil, nil)
}
