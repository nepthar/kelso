// Package caa checks that a name's CAA records stop anyone who controls the
// relay from getting a certificate for it: every CA allowed to issue must be
// limited to dns-01 validation, and to our ACME account when it is known.
package caa

import (
	"context"
	"errors"
	"fmt"
	"net/netip"
	"strings"
	"time"

	"github.com/miekg/dns"
)

// Resolver names the recursive DNS servers CAA queries go to.
type Resolver struct {
	Servers []string // host:port
	Timeout time.Duration
}

// Public is the default: a home's own resolver may answer differently from
// the one a CA uses.
var Public = &Resolver{Servers: []string{"1.1.1.1:53", "8.8.8.8:53", "9.9.9.9:53"}}

const (
	defaultTimeout = 3 * time.Second
	unknownCA      = "<your CA, e.g. letsencrypt.org>"
	unknownAccount = "<your ACME account URI>"
)

// Check implements RFC 8659's climb from name to the first non-empty CAA set
// and returns an error naming the zone-file record to add, change or remove.
// issuer is the CA domain we use and the only one allowed to issue, since a CA
// that ignores validationmethods and accounturi would issue anyway (empty: any
// CA); accountURI is our ACME account (empty: not checked). Lookup failures
// fail closed.
func Check(ctx context.Context, r *Resolver, name, issuer, accountURI string) error {
	base, wildcard := strings.CutPrefix(strings.ToLower(strings.TrimSuffix(name, ".")), "*.")
	issuer = strings.ToLower(issuer)
	node := base
	var records []*dns.CAA
	for {
		rrs, err := r.lookup(ctx, node)
		if err != nil {
			return lookupError{fmt.Errorf("CAA lookup for %s failed, so %s is refused: %w", node, name, err)}
		}
		if len(rrs) > 0 {
			records = rrs
			break
		}
		_, parent, ok := strings.Cut(node, ".")
		if !ok {
			return fmt.Errorf("%s has no CAA record, so any CA may issue for it with any validation method; add %s",
				name, record(base, "issue", suggest(issuer, accountURI)))
		}
		node = parent
	}

	var issue, issuewild []string
	var blockedBy string
	for _, rr := range records {
		switch tag := strings.ToLower(rr.Tag); {
		case tag == "issue":
			issue = append(issue, rr.Value)
		case tag == "issuewild":
			issuewild = append(issuewild, rr.Value)
		case rr.Flag&128 != 0 && tag != "iodef":
			blockedBy = rr.Tag
		}
	}
	if blockedBy != "" {
		if issuer == "" {
			return fmt.Errorf("CAA at %s has the unknown critical property %q; remove it", node, blockedBy)
		}
		return fmt.Errorf("CAA at %s has the unknown critical property %q, which stops every CA including %s; remove it", node, blockedBy, issuer)
	}

	c := checker{name: name, node: node, issuer: issuer, account: accountURI}
	if err := c.check("issue", issue, !wildcard || len(issuewild) == 0); err != nil {
		return err
	}
	if wildcard && len(issuewild) > 0 {
		return c.check("issuewild", issuewild, true)
	}
	return nil
}

type lookupError struct{ error }

// Unknown is whether err from Check says the records could not be read,
// not that they are wrong.
func Unknown(err error) bool {
	var l lookupError
	return errors.As(err, &l)
}

type checker struct {
	name, node, issuer, account string
}

func (c checker) check(tag string, values []string, mustAllowIssuer bool) error {
	if len(values) == 0 {
		return fmt.Errorf("CAA at %s has no %q property, so any CA may issue for %s with any validation method; add %s",
			c.node, tag, c.name, record(c.node, tag, suggest(c.issuer, c.account)))
	}
	issuerAllowed := false
	for _, v := range values {
		domain, params, err := parseIssueValue(v)
		if err != nil {
			return fmt.Errorf("CAA at %s: cannot read %s: %v; replace it with %s",
				c.node, record(c.node, tag, v), err, record(c.node, tag, suggest(c.issuer, c.account)))
		}
		if domain == "" {
			continue
		}
		if c.issuer != "" && domain != c.issuer {
			return fmt.Errorf("CAA at %s lets %s issue for %s, and only %s is trusted to enforce validationmethods and accounturi; remove %s",
				c.node, domain, c.name, c.issuer, record(c.node, tag, v))
		}
		fixed := suggest(domain, c.account)
		if !onlyDNS01(params["validationmethods"]) {
			return fmt.Errorf("CAA at %s lets %s issue for %s without dns-01, so whoever runs the relay could pass its challenge; change %s to %s",
				c.node, domain, c.name, record(c.node, tag, v), record(c.node, tag, fixed))
		}
		if c.account != "" && params["accounturi"] != c.account {
			return fmt.Errorf("CAA at %s lets %s issue for %s to an account other than %s; change %s to %s",
				c.node, domain, c.name, c.account, record(c.node, tag, v), record(c.node, tag, fixed))
		}
		if domain == c.issuer {
			issuerAllowed = true
		}
	}
	if mustAllowIssuer && c.issuer != "" && !issuerAllowed {
		return fmt.Errorf("CAA at %s does not let %s issue for %s, so certificates can't be renewed; add %s",
			c.node, c.issuer, c.name, record(c.node, tag, suggest(c.issuer, c.account)))
	}
	return nil
}

// Record is the zone-file record that lets only issuer issue for node and the
// names under it, by dns-01, to account.
func Record(node, issuer, account string) string {
	return record(node, "issue", suggest(issuer, account))
}

func record(node, tag, value string) string {
	return fmt.Sprintf("%s. CAA 0 %s %q", node, tag, value)
}

func suggest(issuer, account string) string {
	if issuer == "" {
		issuer = unknownCA
	}
	if account == "" {
		account = unknownAccount
	}
	return issuer + "; validationmethods=dns-01; accounturi=" + account
}

func onlyDNS01(methods string) bool {
	if methods == "" {
		return false
	}
	for m := range strings.SplitSeq(methods, ",") {
		if m != "dns-01" {
			return false
		}
	}
	return true
}

// parseIssueValue reads RFC 8659 §4.2: issuer-domain-name [; key=value]...
func parseIssueValue(v string) (string, map[string]string, error) {
	parts := strings.Split(v, ";")
	domain := strings.ToLower(strings.TrimSpace(parts[0]))
	params := map[string]string{}
	for _, p := range parts[1:] {
		p = strings.TrimSpace(p)
		if p == "" {
			continue
		}
		k, val, ok := strings.Cut(p, "=")
		if !ok || k == "" || strings.ContainsAny(k, " \t") {
			return "", nil, fmt.Errorf("malformed parameter %q", p)
		}
		// A CA may match tags case-sensitively or keep the first of two
		// values, so either would leave the record not limiting anything.
		if k != strings.ToLower(k) {
			return "", nil, fmt.Errorf("parameter %q must be lowercase", k)
		}
		if _, dup := params[k]; dup {
			return "", nil, fmt.Errorf("parameter %q appears twice", k)
		}
		params[k] = strings.TrimSpace(val)
	}
	if domain == "" && len(params) > 0 {
		return "", nil, errors.New("parameters without an issuer")
	}
	return domain, params, nil
}

func (r *Resolver) lookup(ctx context.Context, node string) ([]*dns.CAA, error) {
	answer, err := r.query(ctx, node, dns.TypeCAA)
	if err != nil {
		return nil, err
	}
	if err := rejectAliases(node, answer); err != nil {
		return nil, err
	}
	qname := dns.Fqdn(node)
	var out []*dns.CAA
	for _, rr := range answer.Answer {
		if r, ok := rr.(*dns.CAA); ok && answer.Rcode == dns.RcodeSuccess && strings.EqualFold(r.Hdr.Name, qname) {
			out = append(out, r)
		}
	}
	return out, nil
}

// LookupIP asks the same public servers as the CAA checks, even on a split-DNS LAN.
func (r *Resolver) LookupIP(ctx context.Context, host string) ([]netip.Addr, error) {
	return r.lookupIP(ctx, host, false)
}

// Addresses is where host points for the internet, through any alias. It is
// for showing someone, never for a decision LookupIP should make.
func (r *Resolver) Addresses(ctx context.Context, host string) ([]netip.Addr, error) {
	return r.lookupIP(ctx, host, true)
}

func (r *Resolver) lookupIP(ctx context.Context, host string, aliases bool) ([]netip.Addr, error) {
	var ips []netip.Addr
	var problems []error
	for _, kind := range []uint16{dns.TypeA, dns.TypeAAAA} {
		records, err := r.query(ctx, host, kind)
		if err != nil {
			problems = append(problems, err)
			continue
		}
		if !aliases {
			if err := rejectAliases(host, records); err != nil {
				return nil, err
			}
		}
		if records.Rcode == dns.RcodeNameError {
			break
		}
		for _, rr := range records.Answer {
			// An alias's addresses come under the name it leads to.
			if rr.Header().Rrtype != kind || !aliases && !strings.EqualFold(rr.Header().Name, dns.Fqdn(host)) {
				continue
			}
			var raw []byte
			switch v := rr.(type) {
			case *dns.A:
				raw = v.A
			case *dns.AAAA:
				raw = v.AAAA
			}
			if ip, ok := netip.AddrFromSlice(raw); ok {
				ips = append(ips, ip.Unmap())
			}
		}
	}
	if len(ips) == 0 {
		return nil, errors.Join(problems...)
	}
	return ips, nil
}

func (r *Resolver) query(ctx context.Context, node string, kind uint16) (*dns.Msg, error) {
	timeout := r.Timeout
	if timeout == 0 {
		timeout = defaultTimeout
	}
	m := new(dns.Msg)
	m.SetQuestion(dns.Fqdn(node), kind)
	m.SetEdns0(1232, false)

	if len(r.Servers) == 0 {
		return nil, errors.New("no DNS servers configured")
	}
	var problems []string
	for _, server := range r.Servers {
		resp, _, err := (&dns.Client{Net: "udp", Timeout: timeout}).ExchangeContext(ctx, m, server)
		if err == nil && resp.Truncated {
			resp, _, err = (&dns.Client{Net: "tcp", Timeout: timeout}).ExchangeContext(ctx, m, server)
			if err != nil {
				err = fmt.Errorf("answer was truncated and TCP failed: %w", err)
			}
		}
		if err != nil {
			problems = append(problems, fmt.Sprintf("%s: %v", server, err))
			continue
		}

		switch resp.Rcode {
		case dns.RcodeNameError, dns.RcodeSuccess:
			return resp, nil
		default:
			problems = append(problems, fmt.Sprintf("%s answered %s", server, dns.RcodeToString[resp.Rcode]))
		}
	}
	return nil, errors.New(strings.Join(problems, "; "))
}

// A dangling alias can be present even in an NXDOMAIN answer.
func rejectAliases(node string, answer *dns.Msg) error {
	for _, rr := range answer.Answer {
		var relation, target string
		switch v := rr.(type) {
		case *dns.CNAME:
			relation, target = "a CNAME to", v.Target
		case *dns.DNAME:
			relation, target = "under a DNAME to", v.Target
		default:
			continue
		}
		target = strings.TrimSuffix(target, ".")
		return fmt.Errorf("%s is %s %s, so whoever controls %s can override its CAA records; use an A or AAAA record instead", node, relation, target, target)
	}
	return nil
}
