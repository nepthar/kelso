package main

import (
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/netip"
	"net/url"
	"path"
	"slices"
	"strings"
	"sync/atomic"
	"time"

	"github.com/nepthar/kelso/bouncer/tunnel"
)

const (
	maxRules       = 200
	maxRuleAddrs   = 256
	maxRuleText    = 200
	maxRuleID      = 64
	lockdownPrefix = "lockdown-"
	blockedPage    = "This gateway is not accepting this request."
	previewSample  = 20
)

type ruleDoc struct {
	ID        string     `json:"id"`
	When      whenDoc    `json:"when"`
	ExpiresAt *time.Time `json:"expires_at"`
}

type whenDoc struct {
	Addresses []string `json:"addresses"`
	Hosts     []string `json:"hosts"`
	Methods   []string `json:"methods"`
	Path      string   `json:"path"`
	PathIs    string   `json:"path_is"`
	UserAgent string   `json:"user_agent"`
}

// when is a rule's conditions: every one given must hold.
type when struct {
	prefixes  []netip.Prefix // all of them, for the relay
	single    map[netip.Addr]bool
	ranges    []netip.Prefix
	hosts     []string
	methods   []string
	path      string // canonical
	exact     bool
	userAgent string // lower case
}

// request is what a rule looks at: the client the frontend recorded, never a
// claim, and the request as received, with its path canonical.
type request struct {
	addr                          netip.Addr
	host, method, path, userAgent string
}

func newRequest(addr netip.Addr, host, method, target, userAgent string) *request {
	// A rule's path and user agent are at most maxRuleText characters, so
	// these decide every match; the user agent's limit is for memory.
	// Some apps read post as POST.
	return &request{addr: addr, host: host, method: strings.ToUpper(method),
		path: clip(canonicalPath(target), maxRuleText+1), userAgent: clip(userAgent, 1000)}
}

// canonicalPath is p as an app reads it: percent-decoded, with . and ..
// resolved and repeated slashes merged, and in lower case so that a rule also
// holds for an app that ignores case.
func canonicalPath(p string) string {
	if d, err := url.PathUnescape(p); err == nil {
		p = d
	}
	c := path.Clean("/" + p)
	if strings.HasSuffix(p, "/") && c != "/" {
		c += "/"
	}
	return strings.ToLower(c)
}

func (w *when) matches(r *request) bool {
	switch {
	case w.hosts != nil && !slices.Contains(w.hosts, r.host):
	case w.methods != nil && !slices.Contains(w.methods, r.method):
	case w.path != "" && w.exact && r.path != w.path:
	case w.path != "" && !w.exact && !strings.HasPrefix(r.path, w.path):
	case w.userAgent != "" && !strings.Contains(strings.ToLower(r.userAgent), w.userAgent):
	case w.prefixes != nil && !w.single[r.addr] && !slices.ContainsFunc(w.ranges, func(p netip.Prefix) bool { return p.Contains(r.addr) }):
	default:
		return true
	}
	return false
}

// relayable is whether the relay can apply w exactly: it sees only the
// address and the server name, which on a relayed connection is the Host.
func (w *when) relayable() bool {
	return w.methods == nil && w.path == "" && w.userAgent == ""
}

type rule struct {
	id      string
	when    *when
	expires time.Time // zero: until ended
	count   *ruleCount
}

// ruleCount is the requests blocked here and the connections the relay dropped.
type ruleCount struct {
	hits atomic.Int64
	last atomic.Int64 // unix nanoseconds
}

func (c *ruleCount) add(n int64, at time.Time) {
	c.hits.Add(n)
	c.last.Store(at.UnixNano())
}

func (r *rule) live(now time.Time) bool {
	return r.expires.IsZero() || now.Before(r.expires)
}

// blockedBy is the first live rule matching v. Only visitors with a request
// to match, from the internet, are ever blocked.
func (rt *routing) blockedBy(v *visit, now time.Time) *rule {
	if v.req == nil {
		return nil
	}
	for _, r := range rt.rules {
		if r.live(now) && r.when.matches(v.req) {
			return r
		}
	}
	return nil
}

func compileWhen(d whenDoc) (*when, error) {
	w := &when{exact: d.PathIs == "exact", userAgent: strings.ToLower(d.UserAgent)}
	if len(d.Addresses) == 0 && len(d.Hosts) == 0 && len(d.Methods) == 0 && d.Path == "" && d.UserAgent == "" {
		return nil, errors.New("a rule needs at least one condition")
	}
	if len(d.Addresses) > maxRuleAddrs {
		return nil, fmt.Errorf("%d addresses is more than the limit of %d", len(d.Addresses), maxRuleAddrs)
	}
	for _, a := range d.Addresses {
		p, err := parseRuleAddress(a)
		if err != nil {
			return nil, err
		}
		w.prefixes = append(w.prefixes, p)
		if p.IsSingleIP() {
			if w.single == nil {
				w.single = map[netip.Addr]bool{}
			}
			w.single[p.Addr()] = true
		} else {
			w.ranges = append(w.ranges, p)
		}
	}
	for _, h := range d.Hosts {
		if !validHostname(h) || h != strings.ToLower(h) {
			return nil, fmt.Errorf("host %q is not a lower-case host name", h)
		}
		if !slices.Contains(w.hosts, h) { // the relay refuses a name listed twice
			w.hosts = append(w.hosts, h)
		}
	}
	for _, m := range d.Methods {
		if m == "" || len(m) > 20 || strings.ContainsFunc(m, func(r rune) bool { return r < 'A' || r > 'Z' }) {
			return nil, fmt.Errorf("method %q is not an HTTP method in capitals, such as POST", m)
		}
		w.methods = append(w.methods, m)
	}
	switch {
	case d.Path == "" && d.PathIs != "":
		return nil, errors.New("path_is needs a path")
	case d.Path != "" && !strings.HasPrefix(d.Path, "/"):
		return nil, fmt.Errorf("path %q does not start with /", d.Path)
	case d.Path != "" && d.PathIs != "prefix" && d.PathIs != "exact":
		return nil, fmt.Errorf("path_is %q must be \"prefix\" or \"exact\"", d.PathIs)
	case len([]rune(d.Path)) > maxRuleText:
		return nil, fmt.Errorf("the path is longer than %d characters", maxRuleText)
	case len([]rune(d.UserAgent)) > maxRuleText:
		return nil, fmt.Errorf("the user agent is longer than %d characters", maxRuleText)
	}
	if d.Path != "" {
		w.path = canonicalPath(d.Path)
	}
	return w, nil
}

func parseRuleAddress(s string) (netip.Prefix, error) {
	p, err := netip.ParsePrefix(s)
	if err != nil {
		a, aerr := netip.ParseAddr(s)
		if aerr != nil || a.Zone() != "" {
			return p, fmt.Errorf("address %q is not an address or CIDR, such as 203.0.113.0/24", s)
		}
		a = a.Unmap()
		return netip.PrefixFrom(a, a.BitLen()), nil
	}
	if p.Addr().Is4In6() && p.Bits() >= 96 {
		p = netip.PrefixFrom(p.Addr().Unmap(), p.Bits()-96)
	}
	return p.Masked(), nil
}

func compileRules(docs []ruleDoc) ([]*rule, error) {
	if len(docs) > maxRules {
		return nil, fmt.Errorf("%d rules is more than the limit of %d", len(docs), maxRules)
	}
	var out []*rule
	seen := map[string]bool{}
	for _, d := range docs {
		if d.ID == "" || len(d.ID) > maxRuleID {
			return nil, fmt.Errorf("rule id %q must be 1 to %d characters", d.ID, maxRuleID)
		}
		if strings.HasPrefix(d.ID, lockdownPrefix) {
			return nil, fmt.Errorf("rule id %q starts with %q, which is reserved for lockdowns", d.ID, lockdownPrefix)
		}
		if seen[d.ID] {
			return nil, fmt.Errorf("rule %q appears more than once", d.ID)
		}
		seen[d.ID] = true
		w, err := compileWhen(d.When)
		if err != nil {
			return nil, fmt.Errorf("rule %q: %w", d.ID, err)
		}
		r := &rule{id: d.ID, when: w, count: &ruleCount{}}
		if d.ExpiresAt != nil {
			r.expires = *d.ExpiresAt
		}
		out = append(out, r)
	}
	return out, nil
}

// relayPlan is what of the rules one tunnel applies at the relay, in order and
// within the protocol's limits. Every rule is enforced here too, so one left
// out only lets its visitors come this far.
type relayPlan struct {
	filters   []tunnel.Filter // ExpiresIn is set by timed
	deadlines []time.Time
}

func planRelay(rules []*rule, names []string, now time.Time) relayPlan {
	var p relayPlan
	cidrs := 0
	base, _ := json.Marshal(tunnel.Registration{Revision: ^uint64(0), Names: names})
	// Reserve room for the "filters":[...] wrapper and trailing newline.
	usedBytes := len(base) + len(`,"filters":[]`) + 64
	for _, r := range rules {
		// The relay counts whole seconds; a rule ending within one stays home.
		if !r.when.relayable() || !r.live(now.Add(time.Second)) {
			continue
		}
		f := tunnel.Filter{ID: r.id, CIDRs: r.when.prefixes}
		if r.when.hosts != nil {
			f.Names = slices.DeleteFunc(slices.Clone(r.when.hosts), func(h string) bool { return !slices.Contains(names, h) })
			if len(f.Names) == 0 {
				continue
			}
		}
		probe := f
		if !r.expires.IsZero() {
			probe.ExpiresIn = 3153600000
		}
		fb, _ := json.Marshal(probe)
		filterBytes := len(fb) + 1
		if len(p.filters) == tunnel.MaxFilters || cidrs+len(f.CIDRs) > tunnel.MaxCIDRs || usedBytes+filterBytes >= tunnel.MaxMessageSize {
			continue
		}
		cidrs += len(f.CIDRs)
		usedBytes += filterBytes
		p.filters = append(p.filters, f)
		p.deadlines = append(p.deadlines, r.expires)
	}
	return p
}

// maxRelayBans leaves the relay's CIDR limit room for rules.
const maxRelayBans = tunnel.MaxCIDRs / 2

// forRelay is every rule the relay may apply, most urgent first. All bans share
// one filter, as a tunnel takes few; it changes as each ends.
func (rt *routing) forRelay(now time.Time) []*rule {
	live := []netip.Prefix{}
	for p, until := range rt.bans {
		if now.Add(time.Second).Before(until) {
			live = append(live, p)
		}
	}
	if len(live) == 0 {
		return rt.relayRules
	}
	slices.SortFunc(live, func(a, b netip.Prefix) int {
		return cmp.Or(rt.bans[b].Compare(rt.bans[a]), a.Addr().Compare(b.Addr()))
	})
	last := rt.bans[live[0]]
	live = live[:min(len(live), maxRelayBans)]
	bans := &rule{id: lockdownPrefix + "bans", when: &when{prefixes: live}, expires: last}
	return append([]*rule{bans}, rt.relayRules...)
}

func (p relayPlan) timed(now time.Time) []tunnel.Filter {
	out := slices.Clone(p.filters)
	for i, d := range p.deadlines {
		if !d.IsZero() {
			out[i].ExpiresIn = int64(d.Sub(now) / time.Second)
		}
	}
	return out
}

type ruleStatus struct {
	ID   string     `json:"id"`
	Hits int64      `json:"hits"`
	Last *time.Time `json:"last"`
}

func (rt *routing) ruleStatuses() []ruleStatus {
	out := []ruleStatus{}
	if rt == nil {
		return out
	}
	for _, r := range rt.rules {
		s := ruleStatus{ID: r.id, Hits: r.count.hits.Load()}
		if last := r.count.last.Load(); last != 0 {
			at := time.Unix(0, last).UTC().Truncate(time.Second)
			s.Last = &at
		}
		out = append(out, s)
	}
	return out
}

// relayDropped counts connections the relay dropped for a rule.
func (f *Frontend) relayDropped(id string, n uint64) {
	rt := f.routing.Load()
	if i := slices.IndexFunc(rt.rules, func(r *rule) bool { return r.id == id }); i >= 0 {
		rt.rules[i].count.add(int64(n), time.Now())
	}
}

type previewAnswer struct {
	Examined  int            `json:"examined"`
	Oldest    *time.Time     `json:"oldest"`
	Matched   int            `json:"matched"`
	Answered  int            `json:"answered"`
	Addresses int            `json:"addresses"`
	Hosts     map[string]int `json:"hosts"`
	Sample    []*entry       `json:"sample"`
}

// preview applies w to the internet requests in the ring, as enforcing would.
func (f *Frontend) preview(w *when) previewAnswer {
	a := previewAnswer{Hosts: map[string]int{}, Sample: []*entry{}}
	addrs := map[string]bool{}
	entries := f.recent.since(0, showAll)
	for _, e := range slices.Backward(entries) {
		if e.req == nil {
			continue
		}
		a.Examined++
		a.Oldest = &e.Time
		if !w.matches(e.req) {
			continue
		}
		a.Matched++
		if e.Status < 400 {
			a.Answered++
		}
		addrs[e.Client] = true
		a.Hosts[e.Host]++
		if len(a.Sample) < previewSample {
			a.Sample = append(a.Sample, e)
		}
	}
	a.Addresses = len(addrs)
	return a
}

func (f *Frontend) postPreview(w http.ResponseWriter, r *http.Request) {
	var req struct {
		When *whenDoc `json:"when"`
	}
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil || req.When == nil || dec.Decode(&struct{}{}) != io.EOF {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": `a preview needs {"when": {...}}, with only the fields a rule has`})
		return
	}
	wh, err := compileWhen(*req.When)
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, f.preview(wh))
}
