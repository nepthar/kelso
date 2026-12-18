// The kelso-gw frontend: TLS, certificates, routing and proxying for the
// gateway. The Python controller decides access and pushes routes to it.
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

const (
	acmeStorage = "/acme/certmagic"
	adminCerts  = "/admin-cert"
	controlPort = "8003"
)

type settings struct {
	linkKey    string
	domain     string
	email      string
	ca         string
	dnsToken   string
	selfSigned bool
	controller *url.URL
	admin      *url.URL
}

// refusal is a setting the operator must fix before the frontend can start.
type refusal string

func (r refusal) Error() string {
	return "kelso-gw cannot start: " + string(r) + "\nSet it with `kelso config kelso-gw --edit`."
}

func settingsFrom(getenv func(string) string) (settings, error) {
	s := settings{
		linkKey:  getenv("GW_LINK_KEY"),
		domain:   strings.ToLower(strings.TrimSpace(getenv("GW_DOMAIN"))),
		email:    getenv("GW_ACME_EMAIL"),
		ca:       getenv("GW_ACME_CA"),
		dnsToken: getenv("CF_DNS_API_TOKEN"),
		// For tests only, and in no manifest: see selfIssuer.
		selfSigned: getenv("GW_SELF_SIGNED") == "1",
	}
	switch {
	case s.domain == "":
		return s, refusal("domain is not set")
	case !tunnel.ValidHostname(s.domain):
		return s, refusal(fmt.Sprintf("domain %q is not a domain name", s.domain))
	case s.selfSigned:
	case s.email == "":
		return s, refusal("acme_email is not set")
	case s.dnsToken == "":
		return s, refusal("dns_api_token is not set")
	}
	switch provider := getenv("GW_DNS_PROVIDER"); {
	case s.selfSigned || provider == "cloudflare":
	case provider == "":
		return s, refusal("dns_provider is not set")
	default:
		return s, refusal(fmt.Sprintf("dns_provider %q is not one kelso-gw knows; it knows: cloudflare", provider))
	}
	if s.linkKey == "" {
		return s, refusal("link_key is not set")
	}
	var err error
	if s.controller, err = serviceURL(getenv, "GW_CONTROLLER"); err != nil {
		return s, err
	}
	if s.admin, err = serviceURL(getenv, "GW_ADMIN"); err != nil {
		return s, err
	}
	return s, nil
}

func serviceURL(getenv func(string) string, name string) (*url.URL, error) {
	u, err := url.Parse(getenv(name))
	if err != nil || u.Scheme != "http" || u.Host == "" {
		return nil, fmt.Errorf("kelso-gw cannot start: %s must be an http URL such as http://main:8000, set in the bundle's manifest", name)
	}
	return u, nil
}

func main() {
	log.SetFlags(0)
	if len(os.Args) > 1 && os.Args[1] == "healthcheck" {
		if err := healthcheck(os.Getenv("GW_LINK_KEY")); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		return
	}
	s, err := settingsFrom(os.Getenv)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, s); err != nil {
		fmt.Fprintln(os.Stderr, "kelso-gw:", err)
		os.Exit(1)
	}
}

func run(ctx context.Context, s settings) error {
	c, err := newCerts(adminCerts)
	if err != nil {
		return err
	}
	f := newFrontend(s.domain, s.linkKey, s.controller, s.admin, c)
	f.gateways = dockerGateways()
	if f.gateways == nil {
		log.Print("kelso-gw: cannot read this container's routes, so no visitor counts as on the LAN")
	}
	var ls listeners
	for _, l := range []struct {
		ln   *net.Listener
		addr string
	}{{&ls.redirect, ":8000"}, {&ls.visitors, ":4443"}, {&ls.admin, ":8443"}, {&ls.control, ":" + controlPort}} {
		if *l.ln, err = net.Listen("tcp", l.addr); err != nil {
			return err
		}
	}
	if err := c.start(ctx, acmeSettings{domain: s.domain, email: s.email, ca: s.ca, dnsToken: s.dnsToken, storage: acmeStorage, selfSigned: s.selfSigned}); err != nil {
		return err
	}
	log.Printf("kelso-gw: serving %s; waiting for routes from the controller", s.domain)
	shutdown := f.serve(ls)
	<-ctx.Done()
	// Docker kills the process 10 seconds after asking it to stop.
	stopCtx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	shutdown(stopCtx)
	return nil
}

func healthcheck(linkKey string) error {
	req, err := http.NewRequest("GET", "http://127.0.0.1:"+controlPort+"/status", nil)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+linkKey)
	resp, err := (&http.Client{Timeout: 3 * time.Second}).Do(req)
	if err != nil {
		return err
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return errors.New("control listener answered " + resp.Status)
	}
	return nil
}
