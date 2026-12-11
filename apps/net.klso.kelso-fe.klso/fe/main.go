// bouncer is a stateless, end-to-end TLS passthrough reverse proxy over QUIC.
//
// "bouncer relay" runs on a public host (B): it accepts QUIC tunnels from agents
// (C) that prove ownership of a CA-signed server certificate for their domain(s)
// (checked for ServerAuth EKU, not ClientAuth), then routes incoming TLS client
// connections (A) by SNI without terminating TLS, prepending a PROXY protocol v2
// header carrying A's address.
//
// "bouncer agent" runs on C: it dials out to B over QUIC with its domain cert,
// accepts relayed streams, and forwards them (with or without the PROXY v2
// header) to C's local TLS server.
//
// "bouncer gateway" runs on C: it combines the QUIC relay dialer (and optional
// direct HTTPS listener), pre-TLS IP filtering, ACME/static TLS termination,
// forward-auth, and HTTP/1.1+HTTP/2+WebSocket reverse proxying in one binary.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"
)

type stringListFlag []string

func (s *stringListFlag) String() string { return strings.Join(*s, ",") }
func (s *stringListFlag) Set(v string) error {
	*s = append(*s, v)
	return nil
}

func main() {
	log.SetFlags(log.LstdFlags | log.Lmsgprefix)

	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	var err error
	switch os.Args[1] {
	case "relay":
		err = runRelay(ctx, os.Args[2:])
	case "agent":
		err = runAgent(ctx, os.Args[2:])
	case "gateway":
		err = runGateway(ctx, os.Args[2:])
	case "-h", "--help", "help":
		usage()
		return
	default:
		fmt.Fprintf(os.Stderr, "unknown command %q\n\n", os.Args[1])
		usage()
		os.Exit(2)
	}

	if err != nil {
		log.Fatal(err)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, `usage: bouncer <relay|agent|gateway> [flags]

commands:
  relay     run the stateless public SNI-passthrough relay (B)
  agent     dial out to a relay and forward streams to a local TLS backend (C)
  gateway   standalone C-side TLS terminator, IP filter, forward-auth, and reverse proxy

run "bouncer <command> -h" for flags.`)
}

func runRelay(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("relay", flag.ExitOnError)
	tlsAddr := fs.String("tls", ":443", "TCP listen address for incoming TLS clients (A)")
	quicAddr := fs.String("quic", ":4443", "UDP QUIC listen address for agents (C)")
	httpAddr := fs.String("http", ":80", "TCP listen address for HTTP->HTTPS 301 redirects (empty disables)")
	certPath := fs.String("cert", "", "optional TLS certificate for the QUIC listener (self-signed from -key if omitted)")
	keyPath := fs.String("key", "relay.key", "TLS private key for the QUIC listener (generated if missing when -cert is omitted)")
	rootsPath := fs.String("roots", "", "optional PEM file of root CAs for verifying agent certs (system roots if omitted)")
	allowSuffix := fs.String("allow-suffix", "", "comma-separated domain suffixes allowed to register, e.g. .example.com")
	verifyDNS := fs.Bool("verify-dns", true, "verify DNS entries for claimed domains point to this host")
	publicIP := fs.String("public-ip", "", "comma-separated public IPv4/IPv6 addresses for -verify-dns (auto-detected if empty)")
	sniTimeout := fs.Duration("sni-timeout", 5*time.Second, "timeout for reading a client's TLS ClientHello")
	idleTimeout := fs.Duration("idle", defaultIdleTimeout, "close a client connection after this long with no bytes either way (0 disables)")
	statsInterval := fs.Duration("stats-interval", defaultStatsInterval, "log traffic stats every interval (0 disables)")
	maxConns := fs.Int("max-conns", 1024, "maximum concurrent client connections")
	_ = fs.Parse(args)

	if fs.NArg() > 0 {
		return fmt.Errorf("unexpected arguments: %s", strings.Join(fs.Args(), " "))
	}
	if *sniTimeout < 0 {
		return errors.New("-sni-timeout must not be negative")
	}
	if *idleTimeout < 0 {
		return errors.New("-idle must not be negative")
	}
	if *statsInterval < 0 {
		return errors.New("-stats-interval must not be negative")
	}
	if *maxConns < 0 {
		return errors.New("-max-conns must not be negative")
	}

	publicIPs, err := parseIPList(*publicIP)
	if err != nil {
		return fmt.Errorf("-public-ip: %w", err)
	}

	var suffixes []string
	if *allowSuffix != "" {
		suffixes = []string{*allowSuffix}
	}

	r, err := NewRelay(RelayConfig{
		TLSAddr:       *tlsAddr,
		QUICAddr:      *quicAddr,
		HTTPAddr:      *httpAddr,
		CertPath:      *certPath,
		KeyPath:       *keyPath,
		RootsPath:     *rootsPath,
		AllowSuffixes: suffixes,
		VerifyDNS:     *verifyDNS,
		PublicIPs:     publicIPs,
		SNITimeout:    *sniTimeout,
		IdleTimeout:   *idleTimeout,
		StatsInterval: *statsInterval,
		MaxConns:      *maxConns,
		Logger:        log.New(os.Stderr, "bouncer relay: ", log.LstdFlags),
	})
	if err != nil {
		return err
	}
	return r.Run(ctx)
}

func runAgent(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("agent", flag.ExitOnError)
	relayAddr := fs.String("relay", "", "relay QUIC address, e.g. x.domain.com:4443 (required)")
	certPath := fs.String("cert", "", "PEM certificate chain for the domain(s) to claim (required)")
	keyPath := fs.String("key", "", "PEM private key for -cert (required)")
	backendAddr := fs.String("backend", "", "local TLS backend TCP address, e.g. 127.0.0.1:8443 (required)")
	proxyProto := fs.Bool("proxy-protocol", true, "forward PROXY protocol v2 header to -backend (false strips it)")
	relayPin := fs.String("relay-pin", "", "expected relay SPKI pin (sha256:<hex>) for self-signed relays")
	relayCA := fs.String("relay-ca", "", "optional PEM root CA bundle for verifying the relay")
	insecureRelay := fs.Bool("insecure-relay", false, "skip verifying the relay's TLS certificate (not recommended)")
	idleTimeout := fs.Duration("idle", defaultIdleTimeout, "close a forwarded connection after this long with no bytes either way (0 disables)")
	_ = fs.Parse(args)

	if fs.NArg() > 0 {
		return fmt.Errorf("unexpected arguments: %s", strings.Join(fs.Args(), " "))
	}
	if *idleTimeout < 0 {
		return errors.New("-idle must not be negative")
	}

	a, err := NewAgent(AgentConfig{
		RelayAddr:     *relayAddr,
		CertPath:      *certPath,
		KeyPath:       *keyPath,
		BackendAddr:   *backendAddr,
		ProxyProtocol: *proxyProto,
		RelayPin:      *relayPin,
		RelayCAPath:   *relayCA,
		InsecureRelay: *insecureRelay,
		IdleTimeout:   *idleTimeout,
		Logger:        log.New(os.Stderr, "bouncer agent: ", log.LstdFlags),
	})
	if err != nil {
		return err
	}
	return a.Run(ctx)
}

func runGateway(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("gateway", flag.ExitOnError)
	relayAddr := fs.String("relay", "", "relay QUIC address, e.g. x.domain.com:4443")
	listenAddr := fs.String("listen", "", "optional direct HTTPS listen address, e.g. :443")
	controlSock := fs.String("control", "", "optional unix domain socket path for hot-reload control API, e.g. /run/bouncer/control.sock")
	certPath := fs.String("cert", "", "PEM certificate chain (static cert mode)")
	keyPath := fs.String("key", "", "PEM private key (static cert mode)")
	domain := fs.String("domain", "", "domain for automatic ACME DNS-01 certs (<domain> and *.<domain>)")
	acmeEmail := fs.String("acme-email", "", "email address for ACME registration")
	cfToken := fs.String("cloudflare-token", "", "Cloudflare API token for DNS-01 (defaults to CF_DNS_API_TOKEN)")
	acmeDir := fs.String("acme-dir", "./acme", "directory for storing ACME certificates and account state")
	acmeCA := fs.String("acme-ca", "", "optional ACME CA directory URL (defaults to Let's Encrypt production)")
	relayPin := fs.String("relay-pin", "", "expected relay SPKI pin (sha256:<hex>) for self-signed relays")
	relayCA := fs.String("relay-ca", "", "optional PEM root CA bundle for verifying the relay")
	insecureRelay := fs.Bool("insecure-relay", false, "skip verifying the relay's TLS certificate (not recommended)")
	configPath := fs.String("config", "", "JSON file defining routes (and optional forward_auth / ip_filter)")
	forwardAuth := fs.String("forward-auth", "", "forward-auth URL for protected routes and auth IP policy")
	idleTimeout := fs.Duration("idle", defaultIdleTimeout, "idle HTTPS connection timeout (0 disables)")
	statsInterval := fs.Duration("stats-interval", defaultStatsInterval, "log traffic stats every interval (0 disables)")
	dev := fs.Bool("dev", false, "enable POST /v1/dev_inject on the control socket, for previewing the dashboard")
	var routeFlags stringListFlag
	var filterFlags stringListFlag
	fs.Var(&routeFlags, "route", "repeatable host=upstream route, e.g. app.example.com=http://127.0.0.1:8080")
	fs.Var(&filterFlags, "ip-filter", "repeatable IP filter spec: <allow|auth|drop>:<cidr|ip|file>")
	_ = fs.Parse(args)

	if fs.NArg() > 0 {
		return fmt.Errorf("unexpected arguments: %s", strings.Join(fs.Args(), " "))
	}
	if *idleTimeout < 0 {
		return errors.New("-idle must not be negative")
	}
	if *statsInterval < 0 {
		return errors.New("-stats-interval must not be negative")
	}

	var routes []RouteConfig
	var filterSpecs []string
	fwdAuth := *forwardAuth

	if *configPath != "" {
		fileCfg, err := loadGatewayConfigFile(*configPath)
		if err != nil {
			return err
		}
		routes = append(routes, fileCfg.Routes...)
		filterSpecs = append(filterSpecs, fileCfg.IPFilter...)
		if fwdAuth == "" {
			fwdAuth = fileCfg.ForwardAuth
		}
	}
	for _, rf := range routeFlags {
		rc, err := parseRouteFlag(rf)
		if err != nil {
			return err
		}
		routes = append(routes, rc)
	}
	filterSpecs = append(filterSpecs, filterFlags...)

	var ipFilter *IPFilter
	if len(filterSpecs) > 0 {
		var err error
		ipFilter, err = NewIPFilter(filterSpecs)
		if err != nil {
			return err
		}
	}

	hasStatic := *certPath != "" || *keyPath != ""
	hasACME := *domain != ""
	if hasStatic && hasACME {
		return errors.New("cannot specify both -cert/-key and -domain")
	}
	if !hasStatic && !hasACME {
		return errors.New("either -cert/-key or -domain is required")
	}

	var certProvider CertProvider
	var err error
	if hasStatic {
		certProvider, err = NewStaticCertProvider(*certPath, *keyPath)
	} else {
		certProvider, err = NewACMECertProvider(ctx, ACMEConfig{
			Domain:          *domain,
			Email:           *acmeEmail,
			CloudflareToken: *cfToken,
			StorageDir:      *acmeDir,
			CA:              *acmeCA,
		})
	}
	if err != nil {
		return err
	}
	defer certProvider.Close()

	gw, err := NewGateway(GatewayConfig{
		RelayAddr:     *relayAddr,
		ListenAddr:    *listenAddr,
		ControlSocket: *controlSock,
		CertProvider:  certProvider,
		RelayPin:      *relayPin,
		RelayCAPath:   *relayCA,
		InsecureRelay: *insecureRelay,
		Routes:        routes,
		ForwardAuth:   fwdAuth,
		IPFilter:      ipFilter,
		IdleTimeout:   *idleTimeout,
		StatsInterval: *statsInterval,
		Logger:        log.New(os.Stderr, "bouncer gateway: ", log.LstdFlags),
		Dev:           *dev,
	})
	if err != nil {
		return err
	}
	return gw.Run(ctx)
}
