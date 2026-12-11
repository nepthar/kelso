package main

import (
	"context"
	"math"
	"net/http"
	"net/netip"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

const recentSize = 1000

type recentEntry struct {
	seq            uint64
	time           time.Time
	ip             netip.Addr
	host           string
	method         string
	path           string
	query          string
	status         int
	duration       time.Duration
	userAgent      string
	acceptLanguage string
	referer        string
	rule           *compiledRule
	ruleMode       string
}

type recentJSON struct {
	Seq            uint64  `json:"seq"`
	Time           string  `json:"time"`
	IP             string  `json:"ip"`
	Host           string  `json:"host"`
	Method         string  `json:"method"`
	Path           string  `json:"path"`
	Query          string  `json:"query"`
	Status         int     `json:"status"`
	DurationMS     float64 `json:"duration_ms"`
	UserAgent      string  `json:"user_agent"`
	AcceptLanguage string  `json:"accept_language"`
	Referer        string  `json:"referer"`
	RuleID         string  `json:"rule_id"`
	RuleAction     string  `json:"rule_action"`
	RuleMode       string  `json:"rule_mode"`
}

const jsonTimeLayout = "2006-01-02T15:04:05.000Z07:00"

func formatJSONTime(t time.Time) string {
	return t.UTC().Format(jsonTimeLayout)
}

func ipString(a netip.Addr) string {
	if !a.IsValid() {
		return ""
	}
	return a.String()
}

func (e *recentEntry) json() recentJSON {
	out := recentJSON{
		Seq:            e.seq,
		Time:           formatJSONTime(e.time),
		IP:             ipString(e.ip),
		Host:           e.host,
		Method:         e.method,
		Path:           e.path,
		Query:          e.query,
		Status:         e.status,
		DurationMS:     math.Round(float64(e.duration)/float64(time.Microsecond)) / 1000,
		UserAgent:      e.userAgent,
		AcceptLanguage: e.acceptLanguage,
		Referer:        e.referer,
	}
	if e.rule != nil {
		out.RuleID = e.rule.id
		out.RuleAction = string(e.rule.action)
		out.RuleMode = e.ruleMode
	}
	return out
}

// view rebuilds what a rule can see of the recorded request.
func (e *recentEntry) view() reqView {
	hdr := http.Header{}
	for k, v := range map[string]string{"User-Agent": e.userAgent, "Accept-Language": e.acceptLanguage, "Referer": e.referer} {
		if v != "" {
			hdr[k] = []string{v}
		}
	}
	return reqView{ip: e.ip, host: e.host, method: e.method, path: e.path, query: e.query, hdr: hdr}
}

var recordedHeaders = map[string]bool{"User-Agent": true, "Accept-Language": true, "Referer": true}

// truncate copies s when cutting it at a UTF-8 rune boundary, so the entry
// doesn't pin a large original or emit invalid UTF-8.
func truncate(s string, n int) string {
	if len(s) <= n {
		return s
	}
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return strings.Clone(s[:n])
}

func newRecentEntry(v *reqView, start time.Time, status int, dur time.Duration, decide, shadow *compiledRule) recentEntry {
	e := recentEntry{
		time:           start,
		ip:             v.ip,
		host:           truncate(v.host, 128),
		method:         truncate(v.method, 128),
		path:           truncate(v.path, 512),
		query:          truncate(v.query, 512),
		status:         status,
		duration:       dur,
		userAgent:      truncate(headerValue(v.hdr, "User-Agent"), 512),
		acceptLanguage: truncate(headerValue(v.hdr, "Accept-Language"), 128),
		referer:        truncate(headerValue(v.hdr, "Referer"), 512),
	}
	switch {
	case decide != nil:
		e.rule, e.ruleMode = decide, modeEnforce
	case shadow != nil:
		e.rule, e.ruleMode = shadow, modeLogOnly
	}
	return e
}

func headerValue(h http.Header, canon string) string {
	vals := h[canon]
	switch len(vals) {
	case 0:
		return ""
	case 1:
		return vals[0]
	}
	return strings.Join(vals, ", ")
}

type recentRing struct {
	mu      sync.Mutex
	last    uint64
	buf     [recentSize]recentEntry
	wake    chan struct{} // closed by the next add; nil when nobody waits
	waiters int
}

func (r *recentRing) add(e recentEntry) {
	r.mu.Lock()
	r.last++
	e.seq = r.last
	r.buf[(r.last-1)%recentSize] = e
	if r.wake != nil {
		close(r.wake)
		r.wake = nil
	}
	r.mu.Unlock()
}

// since returns entries with seq > after, oldest first.
func (r *recentRing) since(after uint64) []recentEntry {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.sinceLocked(after)
}

// wait is since, but when nothing is newer than after it blocks until something
// is, d passes, or ctx is done.
func (r *recentRing) wait(ctx context.Context, after uint64, d time.Duration) []recentEntry {
	var timeout <-chan time.Time
	r.mu.Lock()
	defer r.mu.Unlock()
	for {
		if out := r.sinceLocked(after); out != nil || d <= 0 {
			return out
		}
		if timeout == nil {
			timer := time.NewTimer(d)
			defer timer.Stop()
			timeout = timer.C
		}
		if r.wake == nil {
			r.wake = make(chan struct{})
		}
		ch := r.wake
		r.waiters++
		r.mu.Unlock()
		var done bool
		select {
		case <-ch:
		case <-timeout:
			done = true
		case <-ctx.Done():
			done = true
		}
		r.mu.Lock()
		r.waiters--
		if r.waiters == 0 {
			r.wake = nil
		}
		if done {
			return r.sinceLocked(after)
		}
	}
}

func (r *recentRing) sinceLocked(after uint64) []recentEntry {
	first := uint64(1)
	if r.last > recentSize {
		first = r.last - recentSize + 1
	}
	if after+1 > first {
		first = after + 1
	}
	if first > r.last {
		return nil
	}
	out := make([]recentEntry, 0, r.last-first+1)
	for s := first; s <= r.last; s++ {
		out = append(out, r.buf[(s-1)%recentSize])
	}
	return out
}
