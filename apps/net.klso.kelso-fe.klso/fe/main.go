// kelso-fe is the HTTPS frontend and reverse-proxy data plane for Kelso.
//
// It terminates TLS (with ACME DNS-01 or static certs), accepts traffic directly
// on -listen and/or over an outbound QUIC tunnel to a bouncer relay, applies
// pre-TLS IP policy and Layer-7 rules, proxies HTTP/1.1, HTTP/2, and WebSockets
// with X-Real-IP and forward-auth, and hot-reloads configuration over a Unix
// domain control socket.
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
)

type stringListFlag []string

func (f *stringListFlag) String() string { return strings.Join(*f, ",") }
func (f *stringListFlag) Set(v string) error {
	*f = append(*f, v)
	return nil
}

func main() {
	log.SetFlags(log.LstdFlags | log.Lmsgprefix)

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	if err := runGateway(ctx, os.Args[1:]); err != nil {
		log.Fatal(err)
	}
}

func runGateway(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("kelso-fe", flag.ExitOnError)
	relayAddr := fs.String("relay", "", "relay QUIC address, e.g. x.domain.com:4443")
	listenAddr := fs.String("listen", "", "optional direct HTTPS listen address, e.g. :443")
	controlSock := fs.String("control", "", "optional unix domain socket path for hot-reload control API, e.g. /run/kelso-fe/control.sock")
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
		Logger:        log.New(os.Stderr, "kelso-fe: ", log.LstdFlags),
		Dev:           *dev,
	})
	if err != nil {
		return err
	}
	return gw.Run(ctx)
}
