package main

import (
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/netip"
	"net/url"
	"path"
	"slices"
	"strings"
	"sync"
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
		if !tunnel.ValidHostname(h) || h != strings.ToLower(h) {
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

type relayPlan struct {
	filters []tunnel.Filter
	next    time.Time
}

func planRelay(rules []*rule, names []string, now time.Time) relayPlan {
	var p relayPlan
	cidrs := 0
	for _, r := range rules {
		if !r.when.relayable() || !r.live(now) {
			continue
		}
		f := tunnel.Filter{ID: r.id, CIDRs: r.when.prefixes}
		if r.when.hosts != nil {
			f.Names = slices.DeleteFunc(slices.Clone(r.when.hosts), func(h string) bool { return !slices.Contains(names, h) })
			if len(f.Names) == 0 {
				continue
			}
		}

		if len(p.filters) == tunnel.MaxFilters || cidrs+len(f.CIDRs) > tunnel.MaxCIDRs {
			continue
		}
		if !r.expires.IsZero() && (p.next.IsZero() || r.expires.Before(p.next)) {
			p.next = r.expires
		}
		cidrs += len(f.CIDRs)
		p.filters = append(p.filters, f)
	}
	return p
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
		out = append(out, r.count.status(r.id))
	}
	return out
}

func (c *ruleCount) status(id string) ruleStatus {
	s := ruleStatus{ID: id, Hits: c.hits.Load()}
	if last := c.last.Load(); last != 0 {
		at := time.Unix(0, last).UTC().Truncate(time.Second)
		s.Last = &at
	}
	return s
}

// relayDropped counts connections the relay dropped for a rule.
func (f *Frontend) relayDropped(id string, n uint64) {
	rt := f.routing.Load()
	if i := slices.IndexFunc(rt.rules, func(r *rule) bool { return r.id == id }); i >= 0 {
		rt.rules[i].count.add(int64(n), time.Now())
		return
	}
	f.retired.add(id, n, time.Now())
}

// retiredRules keeps the counts of rules that just left the config. The
// relay reports its last drops for a rule up to five seconds after the rule
// is gone, and the controller reads the final count from the next status.
type retiredRules struct {
	mu    sync.Mutex
	rules map[string]retiredRule
}

type retiredRule struct {
	count *ruleCount
	at    time.Time
}

const retiredFor = 2 * time.Minute

// swap hands each rule in next the count it had, and keeps the counts of
// the rules that left for retiredFor.
func (rr *retiredRules) swap(old, next []*rule, now time.Time) {
	rr.mu.Lock()
	defer rr.mu.Unlock()
	if rr.rules == nil {
		rr.rules = map[string]retiredRule{}
	}
	for _, r := range old {
		rr.rules[r.id] = retiredRule{r.count, now}
	}
	for _, r := range next {
		if kept, ok := rr.rules[r.id]; ok {
			r.count = kept.count
			delete(rr.rules, r.id)
		}
	}
	rr.expire(now)
}

// expire runs on every use, so a retired rule goes without another config.
func (rr *retiredRules) expire(now time.Time) {
	for id, r := range rr.rules {
		if now.Sub(r.at) > retiredFor {
			delete(rr.rules, id)
		}
	}
}

func (rr *retiredRules) add(id string, n uint64, now time.Time) {
	rr.mu.Lock()
	defer rr.mu.Unlock()
	rr.expire(now)
	if r, ok := rr.rules[id]; ok {
		r.count.add(int64(n), now)
	}
}

func (rr *retiredRules) statuses(now time.Time) []ruleStatus {
	rr.mu.Lock()
	defer rr.mu.Unlock()
	rr.expire(now)
	out := []ruleStatus{}
	for _, id := range slices.Sorted(maps.Keys(rr.rules)) {
		out = append(out, rr.rules[id].count.status(id))
	}
	return out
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

// preview applies w to the internet requests in the ring, of the kind show
// names, as enforcing would.
func (f *Frontend) preview(w *when, show string) previewAnswer {
	a := previewAnswer{Hosts: map[string]int{}, Sample: []*entry{}}
	addrs := map[string]bool{}
	entries := f.recent.since(0, show)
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
		Show string   `json:"show"`
	}
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&req); err != nil || req.When == nil || dec.Decode(&struct{}{}) != io.EOF {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": `a preview needs {"when": {...}}, with only the fields a rule has, and may have "show"`})
		return
	}
	show := cmp.Or(req.Show, showAll)
	wh, err := compileWhen(*req.When)
	if err == nil {
		err = checkShow(show)
	}
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}
	writeJSON(w, http.StatusOK, f.preview(wh, show))
}
