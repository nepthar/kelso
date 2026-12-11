package main

import (
	"bufio"
	"fmt"
	"io"
	"net/netip"
	"os"
	"strings"
	"sync/atomic"
)

type PolicyAction int

const (
	ActionAllow PolicyAction = iota
	ActionAuth
	ActionDrop
)

func (a PolicyAction) String() string {
	switch a {
	case ActionAllow:
		return "allow"
	case ActionAuth:
		return "auth"
	case ActionDrop:
		return "drop"
	default:
		return fmt.Sprintf("unknown(%d)", int(a))
	}
}

func parsePolicyAction(s string) (PolicyAction, error) {
	switch strings.ToLower(strings.TrimSpace(s)) {
	case "allow":
		return ActionAllow, nil
	case "auth":
		return ActionAuth, nil
	case "drop":
		return ActionDrop, nil
	default:
		return ActionAllow, fmt.Errorf("unknown ip-filter action %q (expected allow, auth, or drop)", s)
	}
}

type prefixNode struct {
	child [2]*prefixNode
	match bool
}

type prefixSet struct {
	v4    *prefixNode
	v6    *prefixNode
	count int
}

func canonicalPrefix(p netip.Prefix) netip.Prefix {
	if !p.IsValid() {
		return p
	}
	if p.Addr().Is4In6() && p.Bits() >= 96 {
		p = netip.PrefixFrom(p.Addr().Unmap(), p.Bits()-96)
	}
	return p.Masked()
}

func parsePrefixOrAddr(s string) (netip.Prefix, error) {
	s = strings.TrimSpace(s)
	if strings.Contains(s, "/") {
		p, err := netip.ParsePrefix(s)
		if err != nil {
			return netip.Prefix{}, err
		}
		return canonicalPrefix(p), nil
	}
	addr, err := netip.ParseAddr(s)
	if err != nil {
		return netip.Prefix{}, err
	}
	addr = addr.Unmap()
	return netip.PrefixFrom(addr, addr.BitLen()), nil
}

func (s *prefixSet) insert(p netip.Prefix) {
	p = canonicalPrefix(p)
	if !p.IsValid() {
		return
	}
	var root **prefixNode
	var bytes []byte
	if p.Addr().Is4() {
		b4 := p.Addr().As4()
		bytes = b4[:]
		root = &s.v4
	} else {
		b16 := p.Addr().As16()
		bytes = b16[:]
		root = &s.v6
	}
	if *root == nil {
		*root = &prefixNode{}
	}
	n := *root
	bits := p.Bits()
	for i := 0; i < bits; i++ {
		bit := (bytes[i/8] >> (7 - uint(i%8))) & 1
		if n.child[bit] == nil {
			n.child[bit] = &prefixNode{}
		}
		n = n.child[bit]
	}
	if !n.match {
		n.match = true
		s.count++
	}
}

func (s *prefixSet) contains(addr netip.Addr) bool {
	if s == nil || !addr.IsValid() {
		return false
	}
	addr = addr.Unmap()
	var n *prefixNode
	var bytes []byte
	if addr.Is4() {
		b4 := addr.As4()
		bytes = b4[:]
		n = s.v4
	} else {
		b16 := addr.As16()
		bytes = b16[:]
		n = s.v6
	}
	if n == nil {
		return false
	}
	if n.match {
		return true
	}
	totalBits := len(bytes) * 8
	for i := 0; i < totalBits; i++ {
		bit := (bytes[i/8] >> (7 - uint(i%8))) & 1
		n = n.child[bit]
		if n == nil {
			return false
		}
		if n.match {
			return true
		}
	}
	return false
}

func (s *prefixSet) len() int {
	if s == nil {
		return 0
	}
	return s.count
}

// IPFilter classifies peer IPs into ActionAllow, ActionAuth, or ActionDrop.
// Each tier is stored in an independent atomic.Pointer so allow, drop, and auth
// lists can be compiled off-thread and swapped lock-free without touching each other.
// Precedence: ActionAllow > ActionDrop > ActionAuth > default ActionAllow.
type IPFilter struct {
	allow atomic.Pointer[prefixSet]
	drop  atomic.Pointer[prefixSet]
	auth  atomic.Pointer[prefixSet]

	dropped    atomic.Int64
	forcedAuth atomic.Int64
}

func NewIPFilter(specs []string) (*IPFilter, error) {
	allowSet := &prefixSet{}
	dropSet := &prefixSet{}
	authSet := &prefixSet{}

	for _, spec := range specs {
		action, target, err := splitFilterSpec(spec)
		if err != nil {
			return nil, err
		}
		var dst *prefixSet
		switch action {
		case ActionAllow:
			dst = allowSet
		case ActionDrop:
			dst = dropSet
		case ActionAuth:
			dst = authSet
		}
		if err := loadSpecIntoSet(dst, target); err != nil {
			return nil, err
		}
	}

	f := &IPFilter{}
	f.allow.Store(allowSet)
	f.drop.Store(dropSet)
	f.auth.Store(authSet)
	return f, nil
}

// Replace atomically swaps the compiled prefixSet for one policy tier.
func (f *IPFilter) Replace(action PolicyAction, set *prefixSet) {
	if set == nil {
		set = &prefixSet{}
	}
	switch action {
	case ActionAllow:
		f.allow.Store(set)
	case ActionDrop:
		f.drop.Store(set)
	case ActionAuth:
		f.auth.Store(set)
	}
}

// AddPrefix is intended for initial construction/tests before serving; use Replace
// for lock-free hot reloads.
func (f *IPFilter) AddPrefix(action PolicyAction, p netip.Prefix) {
	var ptr *atomic.Pointer[prefixSet]
	switch action {
	case ActionAllow:
		ptr = &f.allow
	case ActionDrop:
		ptr = &f.drop
	case ActionAuth:
		ptr = &f.auth
	default:
		return
	}
	cur := ptr.Load()
	if cur == nil {
		cur = &prefixSet{}
		ptr.Store(cur)
	}
	cur.insert(p)
}

func splitFilterSpec(spec string) (PolicyAction, string, error) {
	actionStr, target, ok := strings.Cut(spec, ":")
	if !ok || strings.TrimSpace(target) == "" {
		return ActionAllow, "", fmt.Errorf("invalid ip-filter spec %q (expected <allow|auth|drop>:<cidr|ip|file>)", spec)
	}
	action, err := parsePolicyAction(actionStr)
	if err != nil {
		return ActionAllow, "", err
	}
	return action, strings.TrimSpace(target), nil
}

func loadSpecIntoSet(dst *prefixSet, target string) error {
	if prefixes, ok := parseInlinePrefixes(target); ok {
		for _, p := range prefixes {
			dst.insert(p)
		}
		return nil
	}
	return loadNetsetFileInto(dst, target)
}

func parseInlinePrefixes(raw string) ([]netip.Prefix, bool) {
	parts := strings.Split(raw, ",")
	out := make([]netip.Prefix, 0, len(parts))
	for _, part := range parts {
		part = strings.TrimSpace(part)
		if part == "" {
			return nil, false
		}
		p, err := parsePrefixOrAddr(part)
		if err != nil {
			return nil, false
		}
		out = append(out, p)
	}
	return out, len(out) > 0
}

func loadNetsetFileInto(dst *prefixSet, path string) error {
	file, err := os.Open(path)
	if err != nil {
		return fmt.Errorf("open ip-filter list %s: %w", path, err)
	}
	defer file.Close()
	return parseNetsetInto(dst, file, path)
}

// parseNetsetInto reads CIDR/IP lines in standard netset/zone/Spamhaus format
// (one entry per line, '#' or ';' inline comments, blank lines ignored).
func parseNetsetInto(dst *prefixSet, r io.Reader, source string) error {
	scanner := bufio.NewScanner(r)
	lineNo := 0
	for scanner.Scan() {
		lineNo++
		line := scanner.Text()
		if idx := strings.IndexAny(line, "#;"); idx >= 0 {
			line = line[:idx]
		}
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		p, err := parsePrefixOrAddr(line)
		if err != nil {
			return fmt.Errorf("%s:%d: invalid CIDR/IP %q: %w", source, lineNo, line, err)
		}
		dst.insert(p)
	}
	if err := scanner.Err(); err != nil {
		return fmt.Errorf("read %s: %w", source, err)
	}
	return nil
}

func compilePrefixSetFromReader(r io.Reader) (*prefixSet, error) {
	set := &prefixSet{}
	if err := parseNetsetInto(set, r, "request"); err != nil {
		return nil, err
	}
	return set, nil
}

func compilePrefixSetFromLists(cidrs, files []string) (*prefixSet, error) {
	set := &prefixSet{}
	for _, raw := range cidrs {
		p, err := parsePrefixOrAddr(raw)
		if err != nil {
			return nil, fmt.Errorf("invalid CIDR/IP %q: %w", raw, err)
		}
		set.insert(p)
	}
	for _, path := range files {
		if err := loadNetsetFileInto(set, path); err != nil {
			return nil, err
		}
	}
	return set, nil
}

// Lookup returns the policy action for addr without modifying counters.
func (f *IPFilter) Lookup(addr netip.Addr) PolicyAction {
	if f == nil || !addr.IsValid() {
		return ActionAllow
	}
	addr = addr.Unmap()
	if f.allow.Load().contains(addr) {
		return ActionAllow
	}
	if f.drop.Load().contains(addr) {
		return ActionDrop
	}
	if f.auth.Load().contains(addr) {
		return ActionAuth
	}
	return ActionAllow
}

// Allowlisted reports an explicit allowlist match, not the default allow.
func (f *IPFilter) Allowlisted(addr netip.Addr) bool {
	return f != nil && f.allow.Load().contains(addr)
}

// Check classifies addr and increments dropped / forced-auth counters.
func (f *IPFilter) Check(addr netip.Addr) PolicyAction {
	if f == nil {
		return ActionAllow
	}
	action := f.Lookup(addr)
	switch action {
	case ActionDrop:
		f.dropped.Add(1)
	case ActionAuth:
		f.forcedAuth.Add(1)
	}
	return action
}

func (f *IPFilter) Dropped() int64 {
	if f == nil {
		return 0
	}
	return f.dropped.Load()
}

func (f *IPFilter) ForcedAuth() int64 {
	if f == nil {
		return 0
	}
	return f.forcedAuth.Load()
}

func (f *IPFilter) Counts() (allow, drop, auth int) {
	if f == nil {
		return 0, 0, 0
	}
	return f.allow.Load().len(), f.drop.Load().len(), f.auth.Load().len()
}
