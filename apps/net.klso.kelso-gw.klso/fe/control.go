package main

import (
	"bytes"
	"cmp"
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"net/http"
	"net/netip"
	"net/textproto"
	"net/url"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

// configDoc is the whole desired state, as the controller sends it.
type configDoc struct {
	Revision     *int64               `json:"revision"`
	Domains      []domainDoc          `json:"domains"`
	AuthHost     string               `json:"auth_host"`
	LocalOff     bool                 `json:"local_off"`
	InternetOff  bool                 `json:"internet_off"`
	LocalSubnets []string             `json:"local_subnets"`
	Hosts        []hostDoc            `json:"hosts"`
	Relay        *relayConfig         `json:"relay"`
	Connectors   []connectorDoc       `json:"connectors"`
	Rules        []ruleDoc            `json:"rules"`
	Lockdowns    map[string]time.Time `json:"lockdowns"`
}

// domainDoc is a domain the gateway serves names under, with the Cloudflare
// token that may edit its DNS records.
type domainDoc struct {
	Name     string `json:"name"`
	DNSToken string `json:"dns_token"`
}

type relayDoc struct {
	IPv6    string `json:"ipv6"`
	Address string `json:"address"`
	Key     string `json:"key"`
}

// relayConfig adds the operator's limit on relayed visitors at once. Without
// one the relay's own slots are the limit. 0 lets the open ones finish.
type relayConfig struct {
	relayDoc
	Limit *int `json:"limit"`
	// Names are the offered names the relay may carry: the controller leaves
	// out any whose CAA records would let the relay get a certificate.
	Names []string `json:"names"`
}

type connectorDoc struct {
	Peer          string `json:"peer"`
	Name          string `json:"name"`
	ServerName    string `json:"server_name"`
	AddressHeader string `json:"address_header"`
}

type hostDoc struct {
	Revision string   `json:"revision"`
	Blocked  bool     `json:"blocked"`
	Host     string   `json:"host"`
	App      string   `json:"app"`
	Paused   bool     `json:"paused"`
	Upstream string   `json:"upstream"`
	Take     []string `json:"take"`
	Internet bool     `json:"internet"`
}

// routing is a validated config, swapped in whole.
type routing struct {
	revision     int64
	domains      []string
	authHost     string // "" when no domain provides sign-in
	localOff     bool
	internetOff  bool
	localSubnets []netip.Prefix
	hosts        map[string]*route
	sent         map[string]*atomic.Int64 // response bytes, including open streams
	certNames    []string
	// offered holds the names served to the internet through the relay or a
	// source: hosts whose app has Internet on, and the sign-in host when
	// one of them uses it.
	offered       map[string]bool
	relayNames    []string
	relay         *relayDoc
	relayLimit    int
	connectors    map[string]*connector // by server name
	sourcePeers   map[netip.Addr]bool
	sourceHeaders map[string]bool
	rules         []*rule
	retired       []*rule // left the config lately, still counting
	relayRules    []*rule
}

type connector struct {
	name          string
	addressHeader string // canonical
	peer          netip.Addr
}

type route struct {
	revision    string
	blocked     bool
	app         string
	lockedUntil time.Time
	paused      bool
	upstream    *url.URL
	take        map[string]bool // by headerID
	takeNames   []string
}

// compiled is a config's routing, and each domain's DNS token apart from it:
// a routing is read on every request, and only certs has a use for a secret.
type compiled struct {
	rt        *routing
	dnsTokens map[string]string // by domain
}

func (f *Frontend) compile(doc []byte) (*compiled, error) {
	var c configDoc
	dec := json.NewDecoder(bytes.NewReader(doc))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&c); err != nil {
		return nil, fmt.Errorf("the config is not a document this frontend reads: %v", err)
	}
	if err := dec.Decode(&struct{}{}); err != io.EOF {
		return nil, errors.New("the config has more than one JSON document")
	}
	if c.Revision == nil || *c.Revision < 0 {
		return nil, errors.New("the config needs a revision of 0 or more")
	}
	rt := &routing{revision: *c.Revision, authHost: c.AuthHost, localOff: c.LocalOff, internetOff: c.InternetOff, hosts: map[string]*route{},
		offered: map[string]bool{}, connectors: map[string]*connector{},
		sourcePeers: map[netip.Addr]bool{}, sourceHeaders: map[string]bool{}}
	for _, s := range c.LocalSubnets {
		p, err := parseRuleAddress(s)
		if err != nil {
			return nil, fmt.Errorf("local_subnets: %w", err)
		}
		rt.localSubnets = append(rt.localSubnets, p)
	}
	tokens := map[string]string{}
	names := map[string]bool{}
	for _, d := range c.Domains {
		if !validLowerHost(d.Name) || !strings.Contains(d.Name, ".") {
			return nil, fmt.Errorf("domain %q is not a lower-case domain name such as example.com", d.Name)
		}
		if _, twice := tokens[d.Name]; twice {
			return nil, fmt.Errorf("domain %q appears more than once", d.Name)
		}
		if d.DNSToken == "" && !f.certs.selfIssued() {
			return nil, fmt.Errorf("domain %q has no DNS token, so no certificate can be issued for it", d.Name)
		}
		rt.domains = append(rt.domains, d.Name)
		tokens[d.Name] = d.DNSToken
		names["*."+d.Name] = true
	}
	slices.Sort(rt.domains)
	if c.AuthHost != "" {
		if err := rt.checkHost(c.AuthHost); err != nil {
			return nil, fmt.Errorf("auth_host: %w", err)
		}
		names[coveringCert(c.AuthHost)] = true
	}
	locks := map[string]*rule{}
	for _, h := range c.Hosts {
		if err := rt.checkHost(h.Host); err != nil {
			return nil, err
		}
		if h.Host == c.AuthHost || rt.hosts[h.Host] != nil {
			return nil, fmt.Errorf("host %q appears more than once", h.Host)
		}
		// The sign-in cookie is set for the sign-in host's domain alone.
		if !h.Blocked && domainOf(rt.domains, h.Host) != domainOf(rt.domains, c.AuthHost) {
			return nil, fmt.Errorf("host %q is not in the sign-in host's domain", h.Host)
		}
		if h.App == "" {
			return nil, fmt.Errorf("host %q has no app", h.Host)
		}
		r := &route{app: h.App, revision: h.Revision, blocked: h.Blocked, paused: h.Paused, take: map[string]bool{}}
		if h.Upstream != "" || (!h.Paused && !h.Blocked) {
			u, err := url.Parse(h.Upstream)
			if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" ||
				(u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.User != nil {
				return nil, fmt.Errorf("host %q: upstream %q must be an http or https address with no path, such as http://host.docker.internal:41001", h.Host, h.Upstream)
			}
			r.upstream = u
		}
		for _, name := range h.Take {
			if err := checkTake(name); err != nil {
				return nil, fmt.Errorf("host %q: %w", h.Host, err)
			}
			r.take[headerID(name)] = true
			r.takeNames = append(r.takeNames, textproto.CanonicalMIMEHeaderKey(name))
		}
		rt.hosts[h.Host] = r
		names[coveringCert(h.Host)] = true
		if h.Internet {
			rt.offered[h.Host] = true
			if until := c.Lockdowns[h.App]; !until.IsZero() {
				r.lockedUntil = until
				lock := locks[h.App]
				if lock == nil {
					lock = &rule{id: lockdownPrefix + strconv.Itoa(len(locks)), when: &when{}, expires: until}
					locks[h.App] = lock
					rt.relayRules = append(rt.relayRules, lock)
				}
				lock.when.hosts = append(lock.when.hosts, h.Host)
			}
			if c.AuthHost != "" {
				rt.offered[c.AuthHost] = true
			}
		}
	}
	rt.certNames = slices.Sorted(maps.Keys(names))
	if c.Relay != nil {
		if len(c.Relay.Names) > tunnel.MaxNames {
			return nil, fmt.Errorf("the relay serves at most %d names, turn off Internet for some routes", tunnel.MaxNames)
		}
		relay := c.Relay.relayDoc
		if err := tunnel.CheckAddress(relay.Address, relay.IPv6); err != nil {
			return nil, err
		}
		if err := tunnel.CheckKey(relay.Key); err != nil {
			return nil, err
		}
		for _, name := range c.Relay.Names {
			if !rt.offered[name] {
				return nil, fmt.Errorf("relay name %q is not a name offered to the internet", name)
			}
		}
		rt.relayNames = slices.Compact(slices.Sorted(slices.Values(c.Relay.Names)))
		rt.relay, rt.relayLimit = &relay, tunnel.MaxSlots
		if limit := c.Relay.Limit; limit != nil {
			if *limit < 0 || *limit > tunnel.MaxSlots {
				return nil, fmt.Errorf("relay limit %d must be 0 to %d", *limit, tunnel.MaxSlots)
			}
			rt.relayLimit = *limit
		}
	}
	for _, cd := range c.Connectors {
		if err := rt.addConnector(cd); err != nil {
			return nil, err
		}
	}
	var err error
	if rt.rules, err = compileRules(c.Rules); err != nil {
		return nil, err
	}
	// Give lockdowns first claim on the relay's limited filter slots.
	rt.relayRules = append(rt.relayRules, rt.rules...)
	return &compiled{rt, tokens}, nil
}

// validLowerHost is how every host name in a config must be written.
func validLowerHost(h string) bool {
	return tunnel.ValidHostname(h) && h == strings.ToLower(h)
}

// isAuthHost is false for every host while no domain provides sign-in: a
// request with no Host header must not match the missing sign-in host.
func (rt *routing) isAuthHost(host string) bool {
	return rt.authHost != "" && host == rt.authHost
}

// Reserve generated names even after deletion, including a change of sign-in domain.
var sourceName = regexp.MustCompile(`^k[0-9a-f]{32}\.`)
var sourceID = regexp.MustCompile(`^[A-Za-z0-9._-]{1,40}$`)

func sourceIP(raw string) netip.Addr {
	ip, err := netip.ParseAddr(raw)
	ip = ip.Unmap()
	if err != nil || ip.Zone() != "" || ip.IsUnspecified() || ip.IsMulticast() || ip.String() == "255.255.255.255" {
		return netip.Addr{}
	}
	return ip
}

// Keep in sync with the source form. A configured visitor header is stripped on every route.
func visitorHeader(id string) bool {
	switch id {
	case "x-forwarded-for", "x-real-ip":
		return true
	case "accept", "accept-encoding", "accept-language", "authorization", "cache-control",
		"content-length", "content-type", "expect", "origin", "pragma", "range", "referer", "user-agent",
		"x-forwarded-method", "x-forwarded-uri":
		return false
	}
	return !strings.HasPrefix(id, "sec-") && checkTake(id) == nil
}

func (rt *routing) addConnector(cd connectorDoc) error {
	for _, c := range rt.connectors {
		if c.name == cd.Name {
			return fmt.Errorf("source %q appears more than once", cd.Name)
		}
	}
	if !sourceID.MatchString(cd.Name) {
		return errors.New("invalid source name")
	}
	_, domain, _ := strings.Cut(cd.ServerName, ".")
	if !slices.Contains(rt.domains, domain) || !sourceName.MatchString(cd.ServerName) || rt.checkHost(cd.ServerName) != nil {
		return fmt.Errorf("source %q: its server name must be one random label under one of the gateway's domains", cd.Name)
	}
	if rt.hosts[cd.ServerName] != nil || cd.ServerName == rt.authHost || rt.connectors[cd.ServerName] != nil {
		return fmt.Errorf("source %q: its server name is used by a route or another source", cd.Name)
	}
	if !validHeaderName(cd.AddressHeader) {
		return fmt.Errorf("source %q: address_header %q is not a header name", cd.Name, cd.AddressHeader)
	}
	id := headerID(cd.AddressHeader)
	if !visitorHeader(id) {
		return fmt.Errorf("source %q: choose a dedicated visitor IP header", cd.Name)
	}
	peer := sourceIP(cd.Peer)
	if !peer.IsValid() {
		return fmt.Errorf("source %q: expected one peer IP", cd.Name)
	}
	rt.sourcePeers[peer] = true
	rt.sourceHeaders[id] = true
	rt.connectors[cd.ServerName] = &connector{name: cd.Name, addressHeader: textproto.CanonicalMIMEHeaderKey(cd.AddressHeader), peer: peer}
	return nil
}

func (rt *routing) checkHost(h string) error {
	if !validLowerHost(h) {
		return fmt.Errorf("%q is not a lower-case host name", h)
	}
	if domainOf(rt.domains, h) == "" {
		return fmt.Errorf("host %q is not under a domain of this gateway; add its domain on the admin page's Settings", h)
	}
	if slices.Contains(rt.domains, h) {
		return fmt.Errorf("host %q is a domain's own name, which the gateway keeps no certificate for; use a name under it", h)
	}
	return nil
}

func validHeaderName(name string) bool {
	return name != "" && !strings.ContainsFunc(name, func(r rune) bool {
		return !(r == '-' || r >= '0' && r <= '9' || r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z')
	})
}

func checkTake(name string) error {
	id := headerID(name)
	if !validHeaderName(name) {
		return fmt.Errorf("take %q is not a header name", name)
	}
	if forwarded[id] || strings.HasPrefix(id, "x-kelso-gw-") ||
		id == "forwarded" || id == "cookie" || id == "host" || slices.ContainsFunc(hopByHop, func(h string) bool { return headerID(h) == id }) {
		return fmt.Errorf("take %q is a header the frontend sets itself", name)
	}
	return nil
}

func (f *Frontend) controlHandler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("PUT /config", f.putConfig)
	mux.HandleFunc("GET /status", f.getStatus)
	mux.HandleFunc("GET /recent", f.getRecent)
	mux.HandleFunc("POST /drain", f.postDrain)
	mux.HandleFunc("POST /rules/preview", f.postPreview)
	mux.HandleFunc("POST /certificates/retry", f.postRetry)
	want := sha256.Sum256([]byte("Bearer " + f.linkKey))
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got := sha256.Sum256([]byte(r.Header.Get("Authorization")))
		if subtle.ConstantTimeCompare(got[:], want[:]) != 1 {
			writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "the control API needs Authorization: Bearer <link key>"})
			return
		}
		mux.ServeHTTP(w, r)
	})
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(v)
}

func (f *Frontend) putConfig(w http.ResponseWriter, r *http.Request) {
	doc, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 8<<20))
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "the config could not be read: " + err.Error()})
		return
	}
	c, err := f.compile(doc)
	if err != nil {
		log.Printf("kelso-gw: refused a config: %v", err)
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}
	rt := c.rt
	f.swap(rt)
	f.certs.manage(rt.certNames, c.dnsTokens)
	f.tunnels.kick()
	writeJSON(w, http.StatusOK, map[string]int64{"revision": rt.revision})
}

func (f *Frontend) postRetry(w http.ResponseWriter, r *http.Request) {
	var asked struct {
		Domain string `json:"domain"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<10)).Decode(&asked); err != nil || asked.Domain == "" {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "a retry names the domain to try again for"})
		return
	}
	f.certs.retry(asked.Domain)
	writeJSON(w, http.StatusOK, map[string]string{})
}

func (f *Frontend) getStatus(w http.ResponseWriter, _ *http.Request) {
	rt := f.routing.Load()
	var revision *int64
	if rt != nil {
		revision = &rt.revision
	}
	account, accountProblem, list := f.certs.status()
	writeJSON(w, http.StatusOK, map[string]any{
		"instance":     f.instance,
		"revision":     revision,
		"started_at":   f.startedAt.UTC().Format(time.RFC3339),
		"acme_account": account,
		// With the account, all the controller needs to check CAA records.
		"acme_directory": f.certs.directory(),
		"acme_problem":   accountProblem,
		"certificates":   list,
		"self_signed":    f.certs.selfIssued(),
		"relay":          f.tunnels.status(rt),
		"rules":          rt.ruleStatuses(),
		"blocked":        f.blocked.Load(),
	})
}

func (f *Frontend) getRecent(w http.ResponseWriter, r *http.Request) {
	limit := 2 * ringSize
	if raw := r.URL.Query().Get("limit"); raw != "" {
		n, err := strconv.Atoi(raw)
		if err != nil || n < 1 {
			writeJSON(w, http.StatusBadRequest, map[string]string{"error": "limit must be a positive integer"})
			return
		}
		limit = n
	}
	show := cmp.Or(r.URL.Query().Get("show"), showAll)
	if err := checkShow(show); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}
	sent := map[string]int64{}
	if rt := f.routing.Load(); rt != nil {
		for host, counter := range rt.sent {
			sent[host] = counter.Load()
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{"instance": f.instance, "requests": f.recent.snapshot(show, limit), "sent": sent, "elapsed_ms": time.Since(f.startedAt).Milliseconds()})
}

func (f *Frontend) postDrain(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Ack *string `json:"ack"`
	}
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<10))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil || req.Ack == nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": `drain needs {"ack": "<last batch stored, or empty>"}`})
		return
	}
	batch, rows, logins := f.totals.drain(*req.Ack, f.instance)
	writeJSON(w, http.StatusOK, map[string]any{"batch": batch, "rows": rows, "logins": logins, "denied": f.denials.take()})
}

// entry is one visitor request in the ring. Status and the fields above it
// are fixed before it is added; micros and bytes grow while it streams.
type entry struct {
	Time         time.Time
	Client       string
	Peer, Source string
	Origin       string
	Via          string
	Host         string
	App          string
	Method       string
	Path         string
	QueryNames   []string
	UserAgent    string
	Status       int
	Refusal      string
	Rule         string // the id of the rule that blocked it
	Blockable    bool   // whether a rule may apply to it
	req          *request
	routed       bool
	bucket       string // whose lockdown it can count toward: an app's, or signInBucket's
	login        bool   // the controller identified a declared app login path
	toApp        bool   // the app was asked, so a refusal is the app's own
	guess        bool   // the controller says it counts, whatever the answer
	locked       bool   // refused for a lockdown, so it counts nowhere
	micros       atomic.Int64
	bytes        atomic.Int64
}

func (e *entry) MarshalJSON() ([]byte, error) { return json.Marshal(e.fields()) }

func (e *entry) fields() map[string]any {
	return map[string]any{
		"time": e.Time.Format(time.RFC3339Nano), "client": e.Client, "origin": e.Origin,
		"peer": e.Peer, "source": e.Source, "via": e.Via, "host": e.Host, "app": e.App, "method": e.Method, "path": e.Path,
		"query_names": e.QueryNames, "status": e.Status, "ms": float64(e.micros.Load()) / 1000,
		"refusal": e.Refusal, "bytes": e.bytes.Load(), "user_agent": e.UserAgent, "rule": e.Rule, "blockable": e.Blockable,
	}
}

// denied is whether the gateway turned the request away, or the app answered
// that it would not have it. An answer of 5xx is trouble, not a refusal.
func (e *entry) denied() bool {
	if e.Refusal != "" {
		return true
	}
	switch e.Status {
	case http.StatusUnauthorized, http.StatusForbidden, http.StatusMisdirectedRequest, http.StatusTooManyRequests:
		return true
	}
	return !e.routed && e.Status >= 400 && e.Status < 500
}

// guessed is whether the request may have been a guess at a way in: the
// controller says so, or the app itself refused it.
func (e *entry) guessed() bool {
	if e.req == nil || e.locked {
		return false
	}
	refused := e.Status == http.StatusUnauthorized || e.Status == http.StatusForbidden || e.Status == http.StatusTooManyRequests
	return e.guess || e.toApp && refused
}

const (
	ringSize    = 1000
	showAll     = "all"
	showAllowed = "allowed"
	showDenied  = "denied"
)

func checkShow(show string) error {
	if show != showAll && show != showAllowed && show != showDenied {
		return fmt.Errorf("show %q is not all, allowed or denied", show)
	}
	return nil
}

// ring keeps the newest ringSize of each kind, so that a busy app cannot push
// out the requests that led to a lockdown, nor a flood everything else. One that
// counted toward a lockdown and was let through, as to a login path, is in both.
type ring struct {
	mu              sync.Mutex
	allowed, denied []*entry
}

func (r *ring) add(e *entry) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if !e.denied() {
		r.allowed = keep(r.allowed, e)
	}
	if e.denied() || e.guessed() {
		r.denied = keep(r.denied, e)
	}
}

func keep(kept []*entry, e *entry) []*entry {
	if len(kept) == ringSize {
		kept = slices.Delete(kept, 0, 1)
	}
	return append(kept, e)
}

func (r *ring) snapshot(show string, limit int) []*entry {
	r.mu.Lock()
	out := []*entry{}
	if show != showDenied {
		out = append(out, r.allowed...)
	}
	if show != showAllowed {
		out = append(out, r.denied...)
	}
	r.mu.Unlock()

	// A login can be in both rings. Distinct visits can have identical timestamps.
	if show == showAll {
		seen := make(map[*entry]bool, len(out))
		out = slices.DeleteFunc(out, func(e *entry) bool {
			duplicate := seen[e]
			seen[e] = true
			return duplicate
		})
	}
	// Bouncer sends refusals in batches, so arrival order can differ from event time.
	slices.SortStableFunc(out, func(a, b *entry) int { return a.Time.Compare(b.Time) })
	return out[max(0, len(out)-limit):]
}

// signInBucket is where denied requests to the sign-in host count, beside apps.
const signInBucket = "sign-in"

// denials counts each request from the internet that was turned away, once. A
// possible guess counts toward a lockdown of the app it was for, or of domain
// sign-in, until its network has had its share of those. Everything else counts
// against its address and network, which are turned away for a while at shedAt.
// So one network cannot lock an app down, and it takes many to.
type denials struct {
	mu     sync.Mutex
	start  time.Time
	shares map[netip.Prefix]int // by network, since start
	toward map[string]int       // what the controller has not taken yet
	minute time.Time
	own    map[netip.Prefix]int // by address and by network, since minute
	shed   map[netip.Prefix]time.Time
}

const (
	shareWindow = 10 * time.Minute // as long as the controller's LOCKDOWN_WINDOW
	netShare    = 20
	// High enough that an app whose sign-in ran out does not reach it: one page
	// of photos can be a hundred requests.
	shedAt  = 250 // in a minute
	shedFor = time.Minute
	// maxAddrs bounds each map, so a flood of addresses cannot fill memory.
	maxAddrs = 1 << 14
)

func (d *denials) add(e *entry, now time.Time) {
	// What a rule blocks, or a lockdown refuses, is already dealt with.
	if e.req == nil || e.Rule != "" || e.locked || !e.denied() && !e.guessed() {
		return
	}
	host, network := visitorKeys(e.req.addr)
	d.mu.Lock()
	defer d.mu.Unlock()
	if e.guessed() && d.share(network, now) {
		if d.toward == nil {
			d.toward = map[string]int{}
		}
		d.toward[e.bucket]++
		return
	}
	if !sheddable(e.Via, e.req.addr) {
		return
	}
	if d.own == nil || now.Sub(d.minute) >= time.Minute {
		d.minute, d.own = now, map[netip.Prefix]int{}
		maps.DeleteFunc(d.shed, func(_ netip.Prefix, until time.Time) bool { return !now.Before(until) })
	}
	// An address adds at most shedAt to its network, so one alone cannot take
	// its neighbours with it.
	if n := d.own[host]; n >= shedAt || n == 0 && len(d.own) >= maxAddrs {
		return
	}
	d.own[host]++
	d.own[network]++
	if d.own[host] == shedAt {
		d.turnAway(host, now)
	}
	if d.own[network] == 2*shedAt {
		d.turnAway(network, now)
	}
}

// share takes one of network's share of requests that count toward a lockdown.
func (d *denials) share(network netip.Prefix, now time.Time) bool {
	if d.shares == nil || now.Sub(d.start) >= shareWindow {
		d.start, d.shares = now, map[netip.Prefix]int{}
	}
	n := d.shares[network]
	if n >= netShare || n == 0 && len(d.shares) >= maxAddrs {
		return false
	}
	d.shares[network]++
	return true
}

func (d *denials) turnAway(p netip.Prefix, now time.Time) {
	if d.shed == nil {
		d.shed = map[netip.Prefix]time.Time{}
	}
	d.shed[p] = now.Add(shedFor)
	log.Printf("kelso-gw: turning away %s for %s: %d denied requests in a minute", p, shedFor, d.own[p])
}

// shedUntil is when a visitor from a is let in again; zero if it is not shed.
func (d *denials) shedUntil(a netip.Addr, now time.Time) time.Time {
	host, network := visitorKeys(a)
	d.mu.Lock()
	defer d.mu.Unlock()
	for _, p := range []netip.Prefix{network, host} {
		if until := d.shed[p]; now.Before(until) {
			return until
		}
	}
	return time.Time{}
}

// take returns what was counted toward each lockdown since the last call.
func (d *denials) take() map[string]int {
	d.mu.Lock()
	defer d.mu.Unlock()
	toward := d.toward
	if toward == nil {
		toward = map[string]int{}
	}
	d.toward = nil
	return toward
}

// sheddable is whether a stands for its own visitors. Any other way in than the
// relay, an address that is not public is more likely a proxy the gateway was not
// told of, with everyone behind it.
func sheddable(via string, a netip.Addr) bool {
	return via == "relay" || a.IsGlobalUnicast() && !a.IsPrivate() && !sharedAddresses.Contains(a)
}

// visitorKeys are what one visitor can be told apart by, as an IPv6 host can
// pick any address in its /64, and the network one subscriber or server
// customer may hold all of.
func visitorKeys(a netip.Addr) (host, network netip.Prefix) {
	bits, wide := 32, 24
	if a.Is6() {
		bits, wide = 64, 56
	}
	host, _ = a.Prefix(bits)
	network, _ = a.Prefix(wide)
	return host, network
}

// clip keeps at most n characters of s.
func clip(s string, n int) string {
	i := 0
	for j := range s {
		if i == n {
			return s[:j]
		}
		i++
	}
	return s
}

// queryNames keeps the names in a raw query and never its values.
func queryNames(query string) []string {
	names := []string{}
	for part := range strings.FieldsFuncSeq(query, func(r rune) bool { return r == '&' || r == ';' }) {
		name, _, _ := strings.Cut(part, "=")
		name = clip(name, 64)
		if !slices.Contains(names, name) {
			names = append(names, name)
		}
		if len(names) == 20 {
			break
		}
	}
	return names
}

type countKey struct {
	client, host, app, class string
}

type countRow struct {
	Client string `json:"client"`
	Host   string `json:"host"`
	App    string `json:"app"`
	Class  string `json:"class"`
	Count  int64  `json:"count"`
}

// No credentials, URI or request headers travel with a login result.
type appLogin struct {
	Time   int64  `json:"time"`
	Client string `json:"client"`
	App    string `json:"app"`
	Host   string `json:"host"`
	Status int    `json:"status"`
	ToApp  bool   `json:"to_app"`
	Source string `json:"source,omitempty"`
}

// totals counts requests until the controller acknowledges storing them.
// Past limit distinct keys, new clients fold into "other", so a flood of
// addresses costs counts their own row, never the count itself.
type totals struct {
	mu                    sync.Mutex
	limit                 int
	current               map[countKey]int64
	logins, pendingLogins []appLogin
	pending               map[countKey]int64 // sent as batch, not yet acknowledged
	batch                 string
	seq                   int
	drained               time.Time
}

// controllerGone is how long without a drain before stopping no longer waits
// for one; the controller drains every 2 seconds.
const controllerGone = 5 * time.Second

// settle waits until the controller has stored every count, or ctx ends.
func (t *totals) settle(ctx context.Context) {
	for {
		t.mu.Lock()
		done := len(t.current) == 0 && t.pending == nil || time.Since(t.drained) > controllerGone
		t.mu.Unlock()
		if done {
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(50 * time.Millisecond):
		}
	}
}

func (t *totals) add(e *entry) {
	k := countKey{client: e.Client, class: strconv.Itoa(e.Status/100) + "xx"}
	if e.routed {
		k.host, k.app = e.Host, e.App
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.current == nil {
		t.current = map[countKey]int64{}
	}
	_, inCurrent := t.current[k]
	_, inPending := t.pending[k]
	if !inCurrent && !inPending && len(t.current)+len(t.pending) >= t.limit {
		k.client = "other"
	}
	t.current[k]++
	// Fetching a sign-in form is not a successful login. Keep GET failures
	// visible without changing throttling or lockdown accounting.
	if e.login && (e.Method != "GET" || e.Status >= 400) {
		t.logins = append(t.logins, appLogin{e.Time.Unix(), e.Client, e.App, e.Host, e.Status, e.toApp, e.Source})
		// Bound memory even when the controller stops draining.
		if len(t.logins) > ringSize {
			clear(t.logins[:1])
			t.logins = t.logins[1:]
		}
	}
}

// drain returns everything counted and not yet acknowledged. ack is the last
// batch the controller stored.
func (t *totals) drain(ack, instance string) (string, []countRow, []appLogin) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.drained = time.Now()
	if ack != "" && ack == t.batch {
		t.pending, t.batch, t.pendingLogins = nil, "", nil
	}
	if len(t.current) > 0 {
		if t.pending == nil {
			t.pending = map[countKey]int64{}
		}
		for k, n := range t.current {
			t.pending[k] += n
		}
		t.current = nil
		t.pendingLogins = append(t.pendingLogins, t.logins...)
		if n := len(t.pendingLogins) - ringSize; n > 0 {
			t.pendingLogins = slices.Delete(t.pendingLogins, 0, n)
		}
		t.logins = nil
		t.seq++
		t.batch = instance + "-" + strconv.Itoa(t.seq)
	}
	rows := []countRow{}
	for k, n := range t.pending {
		rows = append(rows, countRow{Client: k.client, Host: k.host, App: k.app, Class: k.class, Count: n})
	}
	slices.SortFunc(rows, func(a, b countRow) int {
		return cmp.Or(cmp.Compare(a.Host, b.Host), cmp.Compare(a.Client, b.Client), cmp.Compare(a.Class, b.Class))
	})
	// The handler encodes the snapshot after we release the mutex.
	return t.batch, rows, append([]appLogin{}, t.pendingLogins...)
}

// dockerGateways reads the container's default gateways from /proc, or
// returns nil when it cannot or finds no IPv4 one.
func dockerGateways() map[netip.Addr]bool {
	v4, err := os.ReadFile("/proc/net/route")
	if err != nil {
		return nil
	}
	v6, _ := os.ReadFile("/proc/net/ipv6_route")
	return parseGateways(string(v4), string(v6))
}

func parseGateways(v4, v6 string) map[netip.Addr]bool {
	out := map[netip.Addr]bool{}
	for line := range strings.Lines(v4) {
		f := strings.Fields(line)
		if len(f) < 8 || f[1] != "00000000" || f[7] != "00000000" || f[2] == "00000000" {
			continue
		}
		b, err := hex.DecodeString(f[2])
		if err != nil || len(b) != 4 {
			continue
		}
		out[netip.AddrFrom4([4]byte{b[3], b[2], b[1], b[0]})] = true
	}
	if len(out) == 0 {
		return nil
	}
	for line := range strings.Lines(v6) {
		f := strings.Fields(line)
		if len(f) < 5 || f[1] != "00" {
			continue
		}
		b, err := hex.DecodeString(f[4])
		if err != nil || len(b) != 16 {
			continue
		}
		if a := netip.AddrFrom16([16]byte(b)); !a.IsUnspecified() {
			out[a] = true
		}
	}
	return out
}
