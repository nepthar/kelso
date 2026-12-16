// Bouncer publishes TLS services from behind NAT through a public relay,
// without the relay holding their keys. "bouncer relay" runs on the public
// host; "bouncer agent" runs at home in front of an existing TLS server.
package main

import (
	"context"
	"crypto/x509"
	"errors"
	"flag"
	"fmt"
	"log"
	"net/netip"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/nepthar/kelso/bouncer/caa"
	"github.com/nepthar/kelso/bouncer/relay"
)

const usage = `usage: bouncer <relay|agent> [flags]

  relay   accept tunnels from homes and route visitors to them by TLS server name
  agent   connect a home's TLS server to a relay

Run "bouncer <command> -h" for flags.`

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, usage)
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	var err error
	switch os.Args[1] {
	case "relay":
		err = runRelay(ctx, os.Args[2:], log.New(os.Stderr, "bouncer relay: ", log.LstdFlags))
	case "agent":
		err = runAgent(ctx, os.Args[2:], log.New(os.Stderr, "bouncer agent: ", log.LstdFlags))
	case "-h", "--help", "help":
		fmt.Println(usage)
		return
	default:
		fmt.Fprintf(os.Stderr, "unknown command %q\n\n%s\n", os.Args[1], usage)
		os.Exit(2)
	}
	if errors.Is(err, flag.ErrHelp) {
		return
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "bouncer:", err)
		if errors.As(err, new(*refusal)) {
			os.Exit(2)
		}
		os.Exit(1)
	}
}

// refusal is an error from checking flags, before anything has changed.
type refusal struct{ err error }

func refuse(err error) error     { return &refusal{err} }
func (r *refusal) Error() string { return r.err.Error() }
func (r *refusal) Unwrap() error { return r.err }

func parse(fs *flag.FlagSet, args []string) error {
	if err := fs.Parse(args); err != nil {
		return refuse(err)
	}
	if fs.NArg() > 0 {
		return refuse(fmt.Errorf("unexpected arguments: %s", strings.Join(fs.Args(), " ")))
	}
	return nil
}

func runRelay(ctx context.Context, args []string, logger *log.Logger) error {
	fs := flag.NewFlagSet("relay", flag.ContinueOnError)
	tlsAddr := fs.String("tls", ":443", "TCP address for visitors' TLS connections")
	quicAddr := fs.String("quic", ":4443", "UDP address for homes' QUIC tunnels")
	httpAddr := fs.String("http", ":80", "TCP address for HTTP to HTTPS redirects (empty disables)")
	certPath := fs.String("cert", "", "optional CA-signed certificate for the QUIC listener (self-signed from -key if omitted)")
	keyPath := fs.String("key", "relay.key", "private key for the QUIC listener; created if missing when -cert is omitted")
	rootsPath := fs.String("roots", "", "PEM file of CAs to verify home certificates (system roots if omitted)")
	allowSuffix := fs.String("allow-suffix", "", "comma-separated domains homes may register names under, e.g. example.com")
	verifyDNS := fs.Bool("verify-dns", true, "refuse names whose DNS does not point to this host")
	publicIP := fs.String("public-ip", "", "comma-separated public addresses for -verify-dns (detected if empty)")
	verifyCAA := fs.Bool("verify-caa", true, "refuse names whose CAA records let a CA issue without dns-01")
	caaResolvers := fs.String("caa-resolvers", strings.Join(caa.Public.Servers, ","), "comma-separated DNS servers (host:port) for CAA lookups")
	sniTimeout := fs.Duration("sni-timeout", 5*time.Second, "time a visitor has to send its TLS ClientHello")
	idle := fs.Duration("idle", relay.DefaultIdleTimeout, "close a visitor connection after this long with no bytes either way (0 disables)")
	statsInterval := fs.Duration("stats-interval", relay.DefaultStatsInterval, "log traffic stats this often, when there were any visitors (0 disables)")
	verbose := fs.Bool("verbose", false, "log every visitor connection")
	maxConns := fs.Int("max-conns", relay.DefaultMaxConns, "maximum concurrent visitor connections")
	maxConnsPerAddr := fs.Int("max-conns-per-address", relay.DefaultMaxConnsPerAddr, "maximum concurrent connections from one visitor address, or one IPv6 /64")
	maxTunnels := fs.Int("max-tunnels", 256, "maximum concurrent home tunnels")
	if err := parse(fs, args); err != nil {
		return err
	}

	suffixes, err := relay.ParseSuffixes(*allowSuffix)
	if err != nil {
		return refuse(err)
	}
	var publicIPs []netip.Addr
	for s := range strings.SplitSeq(*publicIP, ",") {
		if s = strings.TrimSpace(s); s == "" {
			continue
		}
		ip, err := netip.ParseAddr(s)
		if err != nil {
			return refuse(fmt.Errorf("-public-ip %q is not an IP address", s))
		}
		publicIPs = append(publicIPs, ip)
	}
	var roots *x509.CertPool
	if *rootsPath != "" {
		if roots, err = loadRoots(*rootsPath); err != nil {
			return err
		}
	}
	r, err := relay.New(relay.Config{
		TLSAddr:         *tlsAddr,
		QUICAddr:        *quicAddr,
		HTTPAddr:        *httpAddr,
		CertPath:        *certPath,
		KeyPath:         *keyPath,
		Roots:           roots,
		AllowSuffixes:   suffixes,
		VerifyDNS:       *verifyDNS,
		PublicIPs:       publicIPs,
		VerifyCAA:       *verifyCAA,
		CAAResolver:     &caa.Resolver{Servers: splitList(*caaResolvers)},
		SNITimeout:      *sniTimeout,
		IdleTimeout:     *idle,
		StatsInterval:   *statsInterval,
		MaxConns:        *maxConns,
		MaxConnsPerAddr: *maxConnsPerAddr,
		Verbose:         *verbose,
		MaxTunnels:      *maxTunnels,
		Logger:          logger,
	})
	if err != nil {
		return err
	}
	return r.Run(ctx)
}

func splitList(s string) []string {
	var out []string
	for part := range strings.SplitSeq(s, ",") {
		if part = strings.TrimSpace(part); part != "" {
			out = append(out, part)
		}
	}
	return out
}

func loadRoots(path string) (*x509.CertPool, error) {
	pemBytes, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(pemBytes) {
		return nil, fmt.Errorf("%s has no PEM certificates", path)
	}
	return pool, nil
}
