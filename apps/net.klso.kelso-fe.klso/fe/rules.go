package main

import (
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"net/textproto"
	"regexp"
	"strings"
	"sync/atomic"
	"time"
	"unicode/utf8"
)

// RuleConfig is one Layer-7 rule as pushed over PUT /v1/conf_rules.
type RuleConfig struct {
	ID        string      `json:"id"`
	Note      string      `json:"note,omitempty"`
	Mode      string      `json:"mode"`
	Action    string      `json:"action"`
	ExpiresAt *time.Time  `json:"expires_at,omitempty"`
	When      []RuleMatch `json:"when"`
}

type RuleMatch struct {
	Field  string   `json:"field"`
	Name   string   `json:"name,omitempty"`
	Op     string   `json:"op"`
	Value  *string  `json:"value,omitempty"`
	Values []string `json:"values,omitempty"`
	Negate bool     `json:"negate,omitempty"`
}

type ruleAction string

const (
	ruleAllow ruleAction = "allow"
	ruleAuth  ruleAction = "auth"
	ruleDrop  ruleAction = "drop"
	ruleClose ruleAction = "close"
)

const (
	modeEnforce = "enforce"
	modeLogOnly = "log_only"
)

type compiledRule struct {
	id        string
	mode      string
	action    ruleAction
	expiresAt time.Time
	preds     []predicate
	hits      *atomic.Int64
}

func (r *compiledRule) expired(now time.Time) bool {
	return !r.expiresAt.IsZero() && !now.Before(r.expiresAt)
}

type ruleSet struct {
	rules []*compiledRule
}

// reqView is what a predicate sees: a live request or a recorded one.
type reqView struct {
	ip     netip.Addr
	host   string
	method string
	path   string
	query  string
	hdr    http.Header
}

func viewOfRequest(req *http.Request) reqView {
	return reqView{
		ip:     parsePeerAddr(req.RemoteAddr),
		host:   hostOnly(req.Host),
		method: strings.ToUpper(req.Method),
		path:   req.URL.Path,
		query:  req.URL.RawQuery,
		hdr:    req.Header,
	}
}

func parsePeerAddr(remoteAddr string) netip.Addr {
	addr, _ := netip.ParseAddr(remoteIPFromAddrString(remoteAddr))
	return addr.Unmap()
}

func hostOnly(h string) string {
	if host, _, err := net.SplitHostPort(h); err == nil {
		h = host
	}
	return normalizeHost(h)
}

type predField int

const (
	fieldIP predField = iota
	fieldHost
	fieldMethod
	fieldPath
	fieldQuery
	fieldHeader
)

type predOp int

const (
	opPresent predOp = iota
	opMissing
	opEq
	opPrefix
	opContains
	opIn
	opRegex
)

type predicate struct {
	field  predField
	header string
	op     predOp
	value  string
	set    map[string]struct{}
	ips    *prefixSet
	re     *regexp.Regexp
	negate bool
}

func (p *predicate) match(v *reqView) bool {
	return p.test(v) != p.negate
}

func (p *predicate) test(v *reqView) bool {
	if p.field == fieldIP {
		return p.ips.contains(v.ip)
	}
	var s string
	switch p.field {
	case fieldHost:
		s = v.host
	case fieldMethod:
		s = v.method
	case fieldPath:
		s = v.path
	case fieldQuery:
		s = v.query
	case fieldHeader:
		switch p.op {
		case opPresent:
			return len(v.hdr[p.header]) > 0
		case opMissing:
			return len(v.hdr[p.header]) == 0
		}
		s = headerValue(v.hdr, p.header)
	}
	switch p.op {
	case opPresent:
		return s != ""
	case opMissing:
		return s == ""
	case opEq:
		return s == p.value
	case opPrefix:
		return strings.HasPrefix(s, p.value)
	case opContains:
		return strings.Contains(s, p.value)
	case opIn:
		_, ok := p.set[s]
		return ok
	case opRegex:
		return p.re.MatchString(s)
	}
	return false
}

func matchAll(preds []predicate, v *reqView) bool {
	for i := range preds {
		if !preds[i].match(v) {
			return false
		}
	}
	return true
}

// evaluate walks the rules in order, bumping hit counters. decide is the first
// matching enforce rule; shadow is the first matching log_only rule before it.
func (rs *ruleSet) evaluate(v *reqView, now time.Time) (decide, shadow *compiledRule) {
	if rs == nil {
		return nil, nil
	}
	for _, r := range rs.rules {
		if r.expired(now) || !matchAll(r.preds, v) {
			continue
		}
		r.hits.Add(1)
		if r.mode == modeLogOnly {
			if shadow == nil {
				shadow = r
			}
			continue
		}
		return r, shadow
	}
	return nil, shadow
}

// compileRules validates cfgs and carries hit counters over from prev by id.
func compileRules(cfgs []RuleConfig, prev *ruleSet) (*ruleSet, error) {
	oldHits := map[string]*atomic.Int64{}
	if prev != nil {
		for _, r := range prev.rules {
			oldHits[r.id] = r.hits
		}
	}
	seen := map[string]bool{}
	out := &ruleSet{rules: make([]*compiledRule, 0, len(cfgs))}
	for i, rc := range cfgs {
		r, err := compileRule(rc)
		if err != nil {
			if validRuleID(rc.ID) {
				return nil, fmt.Errorf("rule %q: %w", rc.ID, err)
			}
			return nil, fmt.Errorf("rules[%d]: %w", i, err)
		}
		if seen[r.id] {
			return nil, fmt.Errorf("rule %q: id is used twice", r.id)
		}
		seen[r.id] = true
		if h, ok := oldHits[r.id]; ok {
			r.hits = h
		}
		out.rules = append(out.rules, r)
	}
	return out, nil
}

func validRuleID(id string) bool {
	if len(id) < 1 || len(id) > 64 {
		return false
	}
	for _, c := range id {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '.' || c == '_' || c == '-') {
			return false
		}
	}
	return true
}

func compileRule(rc RuleConfig) (*compiledRule, error) {
	if !validRuleID(rc.ID) {
		return nil, fmt.Errorf("id %q must be 1-64 characters of A-Z a-z 0-9 . _ -", rc.ID)
	}
	if utf8.RuneCountInString(rc.Note) > 200 {
		return nil, errors.New("note is longer than 200 characters")
	}
	if rc.Mode != modeEnforce && rc.Mode != modeLogOnly {
		return nil, fmt.Errorf("mode %q must be enforce or log_only", rc.Mode)
	}
	action := ruleAction(rc.Action)
	switch action {
	case ruleAllow, ruleAuth, ruleDrop, ruleClose:
	default:
		return nil, fmt.Errorf("action %q must be allow, auth, drop or close", rc.Action)
	}
	preds, err := compilePredicates(rc.When)
	if err != nil {
		return nil, err
	}
	r := &compiledRule{id: rc.ID, mode: rc.Mode, action: action, preds: preds, hits: new(atomic.Int64)}
	if rc.ExpiresAt != nil {
		r.expiresAt = *rc.ExpiresAt
	}
	return r, nil
}

func compilePredicates(when []RuleMatch) ([]predicate, error) {
	if len(when) == 0 {
		return nil, errors.New("when needs at least one condition")
	}
	preds := make([]predicate, 0, len(when))
	for i, m := range when {
		p, err := compilePredicate(m)
		if err != nil {
			return nil, fmt.Errorf("when[%d]: %w", i, err)
		}
		preds = append(preds, p)
	}
	return preds, nil
}

var predFields = map[string]predField{
	"ip": fieldIP, "host": fieldHost, "method": fieldMethod,
	"path": fieldPath, "query": fieldQuery, "header": fieldHeader,
}

var predOps = map[string]predOp{
	"present": opPresent, "missing": opMissing, "eq": opEq, "prefix": opPrefix,
	"contains": opContains, "in": opIn, "regex": opRegex,
}

func compilePredicate(m RuleMatch) (predicate, error) {
	field, ok := predFields[m.Field]
	if !ok {
		return predicate{}, fmt.Errorf("field %q must be ip, host, method, path, query or header", m.Field)
	}
	op, ok := predOps[m.Op]
	if !ok {
		return predicate{}, fmt.Errorf("op %q must be present, missing, eq, prefix, contains, in or regex", m.Op)
	}
	p := predicate{field: field, op: op, negate: m.Negate}

	if field == fieldHeader {
		name := strings.TrimSpace(m.Name)
		if name == "" {
			return predicate{}, errors.New("header needs a name")
		}
		p.header = textproto.CanonicalMIMEHeaderKey(name)
	} else if m.Name != "" {
		return predicate{}, fmt.Errorf("name is only for header, not %s", m.Field)
	}

	switch op {
	case opPresent, opMissing:
		if m.Value != nil || m.Values != nil {
			return predicate{}, fmt.Errorf("%s takes no value", m.Op)
		}
	case opIn:
		if m.Value != nil {
			return predicate{}, errors.New("in takes values, not value")
		}
		if len(m.Values) == 0 {
			return predicate{}, errors.New("in needs a non-empty values list")
		}
	default:
		if m.Values != nil {
			return predicate{}, fmt.Errorf("%s takes value, not values", m.Op)
		}
		if m.Value == nil {
			return predicate{}, fmt.Errorf("%s needs a value", m.Op)
		}
	}

	if field == fieldIP {
		vals := m.Values
		switch op {
		case opEq:
			vals = []string{*m.Value}
		case opIn:
		default:
			return predicate{}, fmt.Errorf("ip accepts only eq and in, not %s", m.Op)
		}
		p.ips = &prefixSet{}
		for _, s := range vals {
			pfx, err := parsePrefixOrAddr(s)
			if err != nil {
				return predicate{}, fmt.Errorf("%q is not an IP or CIDR", s)
			}
			p.ips.insert(pfx)
		}
		return p, nil
	}

	norm := func(s string) string {
		switch field {
		case fieldHost:
			return strings.ToLower(s)
		case fieldMethod:
			return strings.ToUpper(s)
		}
		return s
	}
	switch op {
	case opIn:
		p.set = make(map[string]struct{}, len(m.Values))
		for _, s := range m.Values {
			p.set[norm(s)] = struct{}{}
		}
	case opRegex:
		re, err := regexp.Compile(*m.Value)
		if err != nil {
			return predicate{}, fmt.Errorf("regex %q: %w", *m.Value, err)
		}
		p.re = re
	case opEq, opPrefix, opContains:
		p.value = norm(*m.Value)
	}
	return p, nil
}

type ruleStat struct {
	ID      string `json:"id"`
	Mode    string `json:"mode"`
	Action  string `json:"action"`
	Hits    int64  `json:"hits"`
	Expired bool   `json:"expired"`
}

func (rs *ruleSet) stats(now time.Time) []ruleStat {
	out := make([]ruleStat, 0, len(rs.rules))
	for _, r := range rs.rules {
		out = append(out, ruleStat{ID: r.id, Mode: r.mode, Action: string(r.action), Hits: r.hits.Load(), Expired: r.expired(now)})
	}
	return out
}
